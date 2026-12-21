#!/usr/bin/env python3
"""
PiCam: Pi Zero W camera stream with a phone-friendly Wi-Fi settings page.

Pages (open on phone / computer / headset browser):
    /           normal view
    /vr         side-by-side view for Gear VR / Cardboard
    /settings   switch between home Wi-Fi and the PiCam hotspot, join networks

Addresses:
    Home Wi-Fi:   http://picam.local:8000/
    PiCam hotspot: http://10.42.0.1:8000/

At startup, if no Wi-Fi is connected within BOOT_WAIT seconds, the Pi starts
its own hotspot automatically.
"""

import hashlib
import io
import json
import logging
import os
import shutil
import socketserver
import ssl
import subprocess
import threading
import time
import urllib.request
from http import server
from threading import Condition

from picamera2 import Picamera2
from picamera2.encoders import MJPEGEncoder, Quality
from picamera2.outputs import FileOutput

# ---- Camera settings (lower these if the stream lags) ----------------------
WIDTH, HEIGHT = 640, 480
FRAMERATE = 24
PORT = 8000
QUALITY = Quality.MEDIUM     # LOW / MEDIUM / HIGH / VERY_HIGH
FLIP = True                  # rotate 180 degrees
ZOOM_MAX = 4.0               # highest binocular zoom (sensor crop)
SECURE_PORT = 8443           # https, needed for VR head tracking

# ---- Head-tracking servos (GPIO12 = pan, GPIO13 = tilt, hardware PWM) -------
PAN_LIMIT = 80               # degrees left/right the camera may turn
TILT_UP_LIMIT = 35           # degrees up
TILT_DOWN_LIMIT = 25         # degrees down
PAN_INVERT = False           # set True if the camera turns the wrong way
TILT_INVERT = False
PAN_TRIM = 0                 # nudge (degrees) if "straight ahead" is a bit off
TILT_TRIM = 0
SERVO_SPEED = 400            # fastest servo movement, degrees per second

# ---- Fire mechanism: a pin that goes high briefly to fire a BB --------------
FIRE_PIN = 17                # GPIO17 = physical pin 11
FIRE_PULSE = 0.15            # seconds the pin stays high for one shot
FIRE_COOLDOWN = 1.0          # minimum seconds between shots
FIRE_ARM_TIMEOUT = 60        # back to SAFE after this many seconds with no headset

# ---- Network settings -------------------------------------------------------
HOTSPOT_CON = "Hotspot"      # NetworkManager connection name
HOTSPOT_SSID = "PiCam"
HOTSPOT_PASS = "picam1234"   # at least 8 characters
BOOT_WAIT = 120              # seconds to wait for home Wi-Fi before hotspot

# ---- Self-update from GitHub -------------------------------------------------
GITHUB_REPO = "Ashleysmith1988/PiCam"
GITHUB_FILE = "pi/pi_stream.py"     # where this script lives in the repository
SCRIPT_PATH = os.path.abspath(__file__)
# Which network the Pi starts on: "hotspot" (standalone, the default) or "home"
STARTUP_FILE = os.path.join(os.path.dirname(SCRIPT_PATH), "picam-network.txt")
HOTSPOT_IP = "10.42.0.1"
# Rescue: a file with this name on the SD card's boot drive (readable from a PC)
# forces home Wi-Fi at start-up
RESCUE_FILE = "/boot/firmware/picam-home.txt"
# -----------------------------------------------------------------------------


# ============================ Network helpers ================================
net_lock = threading.Lock()


def nm(*args, timeout=30):
    """Run nmcli (via sudo if not root). Returns (code, stdout, stderr)."""
    cmd = ["nmcli", *args]
    if os.geteuid() != 0:
        cmd = ["sudo", "-n", *cmd]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout.strip(), r.stderr.strip()
    except subprocess.TimeoutExpired:
        return 1, "", "timeout"


def current_connection():
    _, out, _ = nm("-t", "-f", "GENERAL.CONNECTION", "device", "show", "wlan0")
    return out.split(":", 1)[1].strip() if ":" in out else ""


def hotspot_exists():
    _, out, _ = nm("-t", "-f", "NAME", "connection", "show")
    return HOTSPOT_CON in out.splitlines()


def saved_home_networks():
    _, out, _ = nm("-t", "-f", "NAME,TYPE", "connection", "show")
    names = []
    for line in out.splitlines():
        name, _, typ = line.rpartition(":")
        if typ == "802-11-wireless" and name != HOTSPOT_CON:
            names.append(name.replace("\\:", ":"))
    return names


def dhcp_available():
    """The hotspot hands out addresses with dnsmasq (package dnsmasq-base)."""
    return shutil.which("dnsmasq") is not None


def ensure_hotspot_profile():
    """(Re)write the hotspot settings every time, using plain WPA2 on
    2.4 GHz channel 6 - the combination every device (Oculus Go included) accepts."""
    settings = [
        "connection.autoconnect", "no",
        "802-11-wireless.ssid", HOTSPOT_SSID,
        "802-11-wireless.mode", "ap",
        "802-11-wireless.band", "bg",
        "802-11-wireless.channel", "6",
        "ipv4.method", "shared",
        "ipv4.addresses", HOTSPOT_IP + "/24",
        "ipv6.method", "disabled",
        "wifi-sec.key-mgmt", "wpa-psk",
        "wifi-sec.proto", "rsn",
        "wifi-sec.pairwise", "ccmp",
        "wifi-sec.group", "ccmp",
        "wifi-sec.pmf", "disable",
        "wifi-sec.psk", HOTSPOT_PASS,
    ]
    if hotspot_exists():
        code, _, err = nm("connection", "modify", HOTSPOT_CON, *settings)
    else:
        code, _, err = nm("connection", "add", "type", "wifi", "ifname", "wlan0",
                          "con-name", HOTSPOT_CON, *settings)
    if code != 0:
        logging.info("Hotspot settings could not be saved: %s", err)
    return code == 0


def start_hotspot():
    if not dhcp_available():
        logging.info("WARNING: dnsmasq-base is not installed - devices can join PiCam "
                     "but won't get an address. Fix: sudo apt install -y dnsmasq-base")
    ensure_hotspot_profile()
    code, _, err = nm("connection", "up", HOTSPOT_CON, timeout=45)
    ok = code == 0 and current_connection() == HOTSPOT_CON
    if ok:
        logging.info("Hotspot on: join '%s', then open http://%s:%d/",
                     HOTSPOT_SSID, HOTSPOT_IP, PORT)
    else:
        logging.info("Hotspot FAILED to start: %s", err or "not active")
    return ok


def startup_mode():
    if os.path.exists(RESCUE_FILE):
        return "home"
    try:
        with open(STARTUP_FILE) as f:
            m = f.read().strip()
    except OSError:
        m = "hotspot"
    return m if m in ("hotspot", "home") else "hotspot"


def set_startup_mode(mode):
    with open(STARTUP_FILE, "w") as f:
        f.write(mode)
    logging.info("Start-up network set to %s", mode)


def go_home():
    nm("connection", "down", HOTSPOT_CON)
    time.sleep(2)
    for name in saved_home_networks():
        code, _, _ = nm("connection", "up", name, timeout=45)
        if code == 0:
            logging.info("Connected to home Wi-Fi '%s'", name)
            return True
    logging.info("Home Wi-Fi not found - back to hotspot")
    start_hotspot()
    return False


def join_network(ssid, password):
    already_saved = ssid in saved_home_networks()
    nm("connection", "down", HOTSPOT_CON)
    time.sleep(2)
    nm("device", "wifi", "rescan")
    time.sleep(4)
    args = ["device", "wifi", "connect", ssid]
    if password:
        args += ["password", password]
    code, _, err = nm(*args, timeout=60)
    if code != 0:
        logging.info("Joining '%s' failed: %s", ssid, err)
        if not already_saved:
            nm("connection", "delete", ssid)   # remove the broken profile
        start_hotspot()
        return False
    logging.info("Joined '%s'", ssid)
    return True


def scan_networks():
    _, out, _ = nm("-t", "-f", "SSID,SIGNAL,SECURITY",
                   "device", "wifi", "list", "--rescan", "auto")
    nets = {}
    for line in out.splitlines():
        parts = line.replace("\\:", "\0").split(":")
        if len(parts) < 3:
            continue
        ssid = parts[0].replace("\0", ":")
        if not ssid or ssid == HOTSPOT_SSID:
            continue
        try:
            sig = int(parts[1])
        except ValueError:
            sig = 0
        if ssid not in nets or sig > nets[ssid]["signal"]:
            nets[ssid] = {"ssid": ssid, "signal": sig,
                          "secure": parts[2] not in ("", "--")}
    return sorted(nets.values(), key=lambda n: -n["signal"])


def net_status():
    con = current_connection()
    mode = "hotspot" if con == HOTSPOT_CON else ("home" if con else "none")
    ips = subprocess.run(["hostname", "-I"], capture_output=True,
                         text=True).stdout.split()
    return {"mode": mode, "network": con, "ip": ips[0] if ips else "",
            "saved": saved_home_networks(), "hotspot_ssid": HOTSPOT_SSID,
            "startup": startup_mode(), "dhcp": dhcp_available()}


# ================================ Zoom =======================================
camera = None          # set at start-up
zoom_level = 1.0


def pick_sensor_mode(cam):
    """Choose the most detailed sensor mode that still sees the full view
    and keeps up with FRAMERATE, so zooming in shows real extra detail."""
    try:
        modes = cam.sensor_modes
        full = max(m["crop_limits"][2] * m["crop_limits"][3] for m in modes)
        ok = [m for m in modes
              if m["crop_limits"][2] * m["crop_limits"][3] >= 0.95 * full
              and m.get("fps", 0) >= FRAMERATE]
        if not ok:
            return {}
        best = max(ok, key=lambda m: m["size"][0] * m["size"][1])
        logging.info("Sensor mode %s @ %.0f fps", best["size"], best.get("fps", 0))
        return {"output_size": best["size"], "bit_depth": best["bit_depth"]}
    except Exception as e:
        logging.info("Using default sensor mode (%s)", e)
        return {}


def set_zoom(z):
    """Crop the middle of the sensor. 1.0 = full view."""
    global zoom_level
    z = max(1.0, min(ZOOM_MAX, float(z)))
    try:
        _, (x0, y0, w0, h0), _ = camera.camera_controls["ScalerCrop"]
        ratio = WIDTH / HEIGHT                      # keep the picture 4:3
        if w0 / h0 > ratio:
            nw = int(h0 * ratio); x0 += (w0 - nw) // 2; w0 = nw
        else:
            nh = int(w0 / ratio); y0 += (h0 - nh) // 2; h0 = nh
        w, h = int(w0 / z) & ~1, int(h0 / z) & ~1
        x, y = x0 + (w0 - w) // 2, y0 + (h0 - h) // 2
        camera.set_controls({"ScalerCrop": (x, y, w, h)})
        zoom_level = z
    except Exception as e:
        logging.info("Zoom failed: %s", e)
    return zoom_level


# ============================ Head-tracking servos ===========================
class Servos:
    """Two servos on the Pi's hardware PWM (needs the pwm-2chan overlay)."""
    PERIOD_NS = 20_000_000          # 50 Hz servo signal

    def __init__(self):
        self.chip = None
        self.enabled = False
        self.target = [0.0, 0.0]    # pan, tilt (degrees)
        self.current = [0.0, 0.0]
        self.written = [None, None]
        self.last_input = 0.0
        self.lock = threading.Lock()

    def start(self):
        try:
            for name in sorted(os.listdir("/sys/class/pwm")):
                path = os.path.join("/sys/class/pwm", name)
                with open(os.path.join(path, "npwm")) as f:
                    if int(f.read()) >= 2:
                        self.chip = path
                        break
        except OSError:
            pass
        if not self.chip:
            logging.info("Servos: no hardware PWM found (add the pwm-2chan line to config.txt)")
            return
        try:
            for ch in (0, 1):
                d = os.path.join(self.chip, "pwm%d" % ch)
                if not os.path.isdir(d):
                    self._write(os.path.join(self.chip, "export"), ch)
                    for _ in range(50):              # wait for the files to appear
                        if os.path.exists(os.path.join(d, "enable")):
                            break
                        time.sleep(0.02)
                    time.sleep(0.1)
                self._write(os.path.join(d, "period"), self.PERIOD_NS)
                self._write(os.path.join(d, "duty_cycle"), 1_500_000)
                self._write(os.path.join(d, "enable"), 1)
            self.enabled = True
            logging.info("Servos ready on %s", self.chip)
            threading.Thread(target=self._loop, daemon=True).start()
        except OSError as e:
            logging.info("Servos: could not start PWM (%s)", e)

    @staticmethod
    def _write(path, value):
        with open(path, "w") as f:
            f.write(str(value))

    def look(self, yaw, pitch):
        pan = max(-PAN_LIMIT, min(PAN_LIMIT, float(yaw)))
        tilt = max(-TILT_DOWN_LIMIT, min(TILT_UP_LIMIT, float(pitch)))
        with self.lock:
            self.target = [pan, tilt]
            self.last_input = time.time()

    def _set(self, ch, angle):
        invert = PAN_INVERT if ch == 0 else TILT_INVERT
        trim = PAN_TRIM if ch == 0 else TILT_TRIM
        a = (-angle if invert else angle) + trim
        pulse_us = max(500, min(2500, 1500 + a * 1000 / 90))
        if self.written[ch] is None or abs(self.written[ch] - pulse_us) >= 2:
            self._write(os.path.join(self.chip, "pwm%d" % ch, "duty_cycle"),
                        int(pulse_us * 1000))
            self.written[ch] = pulse_us

    def _loop(self):
        dt = 0.02
        while True:
            with self.lock:
                target = list(self.target)
                idle = time.time() - self.last_input > 2.0
            if idle:                              # nobody looking: drift back to centre
                target = [0.0, 0.0]
            speed = (60 if idle else SERVO_SPEED) * dt
            for ch in (0, 1):
                diff = target[ch] - self.current[ch]
                if abs(diff) < 0.7:              # ignore tiny head wobbles
                    continue
                self.current[ch] += max(-speed, min(speed, diff * 0.5))
            try:
                self._set(0, self.current[0])
                self._set(1, self.current[1])
            except OSError:
                pass
            time.sleep(dt)


servos = Servos()


# ============================== Fire mechanism ===============================
class FireControl:
    """Pulses FIRE_PIN high to fire. Starts SAFE; must be ARMED from the
    head-tracking menu, and returns to SAFE if the headset goes quiet."""

    def __init__(self):
        self.armed = False
        self.armed_at = 0.0
        self.last_shot = 0.0
        self.method = None
        self.device = None
        self.lock = threading.Lock()

    def start(self):
        if shutil.which("pinctrl"):
            self.method = "pinctrl"
        else:
            try:
                from gpiozero import DigitalOutputDevice
                self.device = DigitalOutputDevice(FIRE_PIN, initial_value=False)
                self.method = "gpiozero"
            except Exception as e:
                logging.info("Fire: no way to drive GPIO%d (%s)", FIRE_PIN, e)
                return
        self._set(False)
        logging.info("Fire control ready on GPIO%d (SAFE)", FIRE_PIN)

    def _set(self, on):
        if self.method == "pinctrl":
            subprocess.run(["pinctrl", "set", str(FIRE_PIN), "op", "dh" if on else "dl"],
                           check=False, timeout=3, capture_output=True)
        elif self.method == "gpiozero":
            self.device.value = 1 if on else 0

    def is_armed(self):
        if self.armed and time.time() - max(servos.last_input, self.armed_at) > FIRE_ARM_TIMEOUT:
            self.armed = False
            logging.info("Fire: back to SAFE (no headset for %ds)", FIRE_ARM_TIMEOUT)
        return self.armed

    def arm(self, on):
        self.armed = bool(on)
        self.armed_at = time.time()
        logging.info("Fire: %s", "ARMED" if self.armed else "SAFE")

    def fire(self):
        with self.lock:
            if not self.is_armed():
                return "safe"
            if not self.method:
                return "no-gpio"
            now = time.time()
            if now - self.last_shot < FIRE_COOLDOWN:
                return "cooldown"
            self.last_shot = now
        threading.Thread(target=self._pulse, daemon=True).start()
        return "fired"

    def _pulse(self):
        try:
            self._set(True)
            time.sleep(FIRE_PULSE)
        finally:
            self._set(False)              # always back low, whatever happens
        logging.info("Fire: shot")


gun = FireControl()


# ============================== Secure server ================================
def make_ssl_context():
    """https with a self-made certificate (browsers need https for VR mode)."""
    folder = os.path.dirname(SCRIPT_PATH)
    cert = os.path.join(folder, "picam-cert.pem")
    key = os.path.join(folder, "picam-key.pem")
    if not (os.path.exists(cert) and os.path.exists(key)):
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                        "-keyout", key, "-out", cert, "-days", "3650",
                        "-subj", "/CN=picam"], check=True, capture_output=True)
        logging.info("Made a certificate for https")
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert, key)
    return ctx


# ============================== Self-update ==================================
def _short_hash(data):
    # Line endings are ignored so a Windows/Linux difference isn't "an update"
    return hashlib.sha256(data.replace(b"\r\n", b"\n")).hexdigest()[:10]


def local_version():
    with open(SCRIPT_PATH, "rb") as f:
        return _short_hash(f.read())


def fetch_latest_script():
    url = ("https://api.github.com/repos/%s/contents/%s?ref=main"
           % (GITHUB_REPO, GITHUB_FILE))
    req = urllib.request.Request(url, headers={
        "Accept": "application/vnd.github.raw",
        "User-Agent": "PiCam-Pi",
    })
    with urllib.request.urlopen(req, timeout=20) as r:
        return r.read()


def check_update():
    try:
        data = fetch_latest_script()
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return {"ok": False, "error": "No pi/pi_stream.py found in the GitHub repository"}
        return {"ok": False, "error": "GitHub replied %d" % e.code}
    except Exception:
        return {"ok": False, "error": "Can't reach GitHub - the Pi needs to be on home Wi-Fi"}
    latest = _short_hash(data)
    current = local_version()
    return {"ok": True, "current": current, "latest": latest,
            "available": latest != current}


def install_update():
    data = fetch_latest_script()
    # Safety checks before replacing the running script
    compile(data, "pi_stream.py", "exec")          # raises SyntaxError if broken
    if b"StreamingHandler" not in data:
        raise ValueError("that file doesn't look like the PiCam script")
    with open(SCRIPT_PATH, "rb") as f:
        old = f.read()
    with open(SCRIPT_PATH + ".bak", "wb") as f:   # keep the previous version
        f.write(old)
    tmp = SCRIPT_PATH + ".new"
    with open(tmp, "wb") as f:
        f.write(data.replace(b"\r\n", b"\n"))
    os.replace(tmp, SCRIPT_PATH)
    logging.info("Updated to %s - restarting", _short_hash(data))

    def restart():
        time.sleep(2)
        cmd = ["systemctl", "restart", "picam"]
        if os.geteuid() != 0:
            cmd = ["sudo", "-n"] + cmd
        subprocess.Popen(cmd)
    threading.Thread(target=restart, daemon=True).start()
    return _short_hash(data)


def run_later(fn, *args):
    """Run a network change after the HTTP reply has been sent."""
    def worker():
        time.sleep(1.5)
        with net_lock:
            fn(*args)
    threading.Thread(target=worker, daemon=True).start()


def network_startup():
    """Standalone by default: start the PiCam hotspot. If it won't start,
    fall back to home Wi-Fi so the Pi can still be reached."""
    for _ in range(30):                       # wait for NetworkManager
        if nm("general", "status")[0] == 0:
            break
        time.sleep(1)
    mode = startup_mode()
    logging.info("Start-up network: %s%s", mode,
                 " (rescue file found on the boot drive)" if os.path.exists(RESCUE_FILE) else "")

    if mode == "hotspot":
        time.sleep(3)
        with net_lock:
            for attempt in (1, 2):
                if start_hotspot():
                    return
                time.sleep(5)
            logging.info("Hotspot didn't start - joining home Wi-Fi instead")
            for name in saved_home_networks():
                if nm("connection", "up", name, timeout=45)[0] == 0:
                    logging.info("Connected to home Wi-Fi '%s'", name)
                    return
        return

    # Home mode: use home Wi-Fi, and the hotspot only if it can't be found
    if hotspot_exists():
        nm("connection", "modify", HOTSPOT_CON, "connection.autoconnect", "no")
    for _ in range(BOOT_WAIT):
        c = current_connection()
        if c and c != HOTSPOT_CON:
            return
        time.sleep(1)
    logging.info("No home Wi-Fi after %ds - starting hotspot", BOOT_WAIT)
    with net_lock:
        start_hotspot()


# ================================ Pages ======================================
NORMAL_PAGE = """<!DOCTYPE html>
<html><head><meta name="viewport" content="width=device-width,initial-scale=1">
<title>PiCam - Tiger</title>
<style>
  html,body{margin:0;height:100%;background:#000;overflow:hidden;
            display:flex;align-items:center;justify-content:center;
            font-family:"Courier New",monospace;-webkit-user-select:none;user-select:none}
  /* Stage keeps the camera's 4:3 shape; every overlay sits inside it */
  #stage{position:relative;width:100vw;height:75vw;overflow:hidden}
  #stage img{position:absolute;top:0;left:0;width:100%;height:100%}
  .layer{position:absolute;top:0;left:0;width:100%;height:100%;pointer-events:none}
  .hidden{display:none!important}

  /* ---- Old film ---- */
  body.film #cam{filter:sepia(.45) contrast(1.15) saturate(.7) brightness(.95)}
  #vignette{background:radial-gradient(ellipse at center,transparent 55%,rgba(0,0,0,.75) 100%)}
  #grain{position:absolute;top:0;left:0;width:100%;height:100%;opacity:.16;mix-blend-mode:overlay}

  /* ---- Driver's vision slit: armour plate with a narrow glass block ---- */
  #slit{position:absolute;left:10%;right:10%;top:33%;height:28%;border-radius:6px;
        background:linear-gradient(rgba(70,90,60,.18),rgba(40,55,35,.28));
        box-shadow:0 0 0 200vmax #15150f,
                   inset 0 0 0 3px #3a3a30, inset 0 0 0 6px #0c0c08,
                   inset 0 10px 25px rgba(0,0,0,.7), inset 0 -6px 18px rgba(0,0,0,.6)}
  #plate{background:radial-gradient(circle,#55554a 0 3px,#22221b 4px,transparent 5px) 0 0/64px 64px;
         -webkit-mask:linear-gradient(#000 0 31%,transparent 31% 63%,#000 63%);
                 mask:linear-gradient(#000 0 31%,transparent 31% 63%,#000 63%);opacity:.7}
  #slitlabel{position:absolute;left:0;right:0;top:65%;text-align:center;
             color:#8a8a70;font-size:16px;letter-spacing:.3em}

  /* ---- Gunner's sight: round field of view + reticle ---- */
  #scope{background:radial-gradient(circle at center,transparent 0 41%,#050505 42%)}
  #reticle{width:100%;height:100%}

  /* ---- Binoculars: two eyepieces, 1.6x zoom ---- */
  #zoombar{position:fixed;right:14px;top:50%;margin-top:-95px;z-index:10;
           display:flex;flex-direction:column;align-items:center;transition:opacity .4s}
  #zoombar button{width:64px;height:64px;font:bold 32px sans-serif;color:#eee;
           background:#000a;border:1px solid #888;border-radius:50%}
  #zoombar button:active{background:#7a6a2a}
  #zoomval{color:#e8e2c0;font:bold 18px "Courier New",monospace;margin:12px 0;
           text-shadow:0 0 3px #000}
  #zoombar.faded{opacity:0;pointer-events:none}
  #rotatehint{display:none;position:fixed;left:0;right:0;text-align:center;
              color:#888;font:14px sans-serif}

  /* ---- Phone held upright: picture at the top, controls underneath ---- */
  body.portrait{align-items:flex-start}
  body.portrait nav{left:3vw;right:3vw;gap:8px}
  body.portrait nav a{flex:1;font-size:14px;padding:12px 2px;white-space:nowrap}
  body.portrait #controls{left:3vw;right:3vw;bottom:auto;-webkit-transform:none;transform:none;
           display:grid;grid-template-columns:1fr 1fr 1fr;gap:8px}
  body.portrait #controls button{padding:12px 0;font-size:15px}
  body.portrait #zoombar{right:auto;left:50%;margin-left:-110px;margin-top:0;width:220px;
           flex-direction:row;justify-content:space-between}
  body.portrait #zoomval{margin:0 10px}
  body.portrait #rotatehint{display:block}

  /* ---- Wide screens with room at the sides: controls in the side bars ---- */
  body.side #controls{left:0;bottom:auto;top:50%;-webkit-transform:translateY(-50%);
           transform:translateY(-50%);flex-direction:column;padding:0 8px;box-sizing:border-box}
  body.side #controls{gap:10px}
  body.side #controls button{font-size:16px;padding:14px 2px}
  body.side nav{flex-direction:column;align-items:stretch}
  body.side nav a{font-size:16px;padding:12px 10px}

  /* ---- HUD ---- */
  .hud{position:absolute;color:#e8e2c0;font-size:18px;
       text-shadow:0 0 3px #000,0 0 2px #000;letter-spacing:.08em}
  #h-title{top:3%;left:0;right:0;text-align:center;font-weight:bold}
  #h-rec{bottom:3%;right:3%}
  #recdot{color:#e03030;animation:blink 1s steps(2) infinite}
  @keyframes blink{50%{opacity:0}}
  #h-link{bottom:3%;left:3%}
  .bar{display:inline-block;width:.45em;margin-right:2px;background:#e8e2c0;
       vertical-align:bottom;opacity:.25}
  .bar.on{opacity:1}

  /* ---- Controls (fade out after a few seconds; tap to show) ---- */
  #controls{position:fixed;bottom:10px;left:50%;transform:translateX(-50%);
            display:flex;gap:6px;transition:opacity .4s;z-index:10}
  #controls button{font:bold 16px sans-serif;color:#ddd;background:#000a;
            border:2px solid #777;border-radius:8px;padding:12px 16px}
  #controls button.on{background:#7a6a2a;border-color:#c9b25a;color:#fff}
  #controls.faded{opacity:0;pointer-events:none}
  nav{position:fixed;top:10px;right:10px;display:flex;gap:10px;z-index:10;transition:opacity .4s}
  nav a{color:#fff;font:bold 18px sans-serif;background:#000b;padding:12px 18px;
        border:2px solid #999;border-radius:10px;text-decoration:none;text-align:center}
  nav a:hover,nav a:focus,nav a:active{background:#7a6a2a;border-color:#e8d27a}
  #controls button:hover,#controls button:focus{border-color:#e8d27a;background:#3a3420}
  #controls button.on:hover{background:#8f7d33}
  #zoombar button:hover{border-color:#e8d27a;background:#3a3420}
  nav.faded{opacity:0;pointer-events:none}
</style></head>
<body>
<div id="stage">
  <img id="cam" src="/stream.mjpg">

  <div id="driver" class="layer">
    <div id="plate" class="layer"></div>
    <div id="slit"></div>
    <div id="slitlabel">FAHRERSEHKLAPPE</div>
  </div>

  <div id="gunner" class="layer">
    <div id="scope" class="layer"></div>
    <svg id="reticle" class="layer" viewBox="0 0 400 300" preserveAspectRatio="xMidYMid meet">
      <g fill="none" stroke="#000" stroke-width="2.4" stroke-linejoin="miter">
        <path d="M188 176 L200 150 L212 176"/>
        <path d="M154 176 L160 163 L166 176"/><path d="M234 176 L240 163 L246 176"/>
        <path d="M114 176 L120 163 L126 176"/><path d="M274 176 L280 163 L286 176"/>
        <line x1="200" y1="186" x2="200" y2="232"/>
      </g>
      <g fill="none" stroke="#000" stroke-width="1.6">
        <line x1="165" y1="70" x2="165" y2="130"/>
        <line x1="159" y1="70" x2="171" y2="70"/><line x1="161" y1="85" x2="169" y2="85"/>
        <line x1="159" y1="100" x2="171" y2="100"/><line x1="161" y1="115" x2="169" y2="115"/>
        <line x1="159" y1="130" x2="171" y2="130"/>
      </g>
      <g font-family="Courier New,monospace" font-size="9" fill="#000">
        <text x="175" y="73">20</text><text x="175" y="103">10</text><text x="175" y="133">0</text>
        <text x="180" y="250">TZF 9b</text>
      </g>
    </svg>
  </div>

  <div id="binos" class="layer">
    <svg class="layer" viewBox="0 0 400 300" preserveAspectRatio="none">
      <defs>
        <filter id="soft" x="-10%" y="-10%" width="120%" height="120%">
          <feGaussianBlur stdDeviation="6"/>
        </filter>
        <mask id="eyes">
          <rect width="400" height="300" fill="#fff"/>
          <g filter="url(#soft)">
            <circle cx="148" cy="150" r="100" fill="#000"/>
            <circle cx="252" cy="150" r="100" fill="#000"/>
          </g>
        </mask>
      </defs>
      <rect width="400" height="300" fill="#060606" mask="url(#eyes)"/>
    </svg>
    <svg class="layer" viewBox="0 0 400 300" preserveAspectRatio="xMidYMid meet">
      <g stroke="#000" stroke-width="1.6" fill="none">
        <line x1="130" y1="150" x2="270" y2="150"/>
        <line x1="130" y1="145" x2="130" y2="155"/><line x1="144" y1="147" x2="144" y2="153"/>
        <line x1="158" y1="145" x2="158" y2="155"/><line x1="172" y1="147" x2="172" y2="153"/>
        <line x1="186" y1="145" x2="186" y2="155"/>
        <line x1="214" y1="145" x2="214" y2="155"/><line x1="228" y1="147" x2="228" y2="153"/>
        <line x1="242" y1="145" x2="242" y2="155"/><line x1="256" y1="147" x2="256" y2="153"/>
        <line x1="270" y1="145" x2="270" y2="155"/>
        <path d="M193 150 L200 140 L207 150" stroke-width="2"/>
        <line x1="200" y1="160" x2="200" y2="200"/>
        <line x1="195" y1="170" x2="205" y2="170"/><line x1="195" y1="180" x2="205" y2="180"/>
        <line x1="195" y1="190" x2="205" y2="190"/>
      </g>
      <text x="200" y="268" text-anchor="middle" font-family="Courier New,monospace"
            font-size="10" fill="#9a9478">DF 6x30</text>
    </svg>
  </div>

  <div id="film" class="layer">
    <canvas id="grain" width="128" height="96"></canvas>
    <div id="vignette" class="layer"></div>
  </div>

  <div id="hud" class="layer">
    <div id="h-title" class="hud">PANZERKAMPFWAGEN VI &middot; TIGER</div>
    <div id="h-link" class="hud">LINK <span id="bars"></span> <span id="lat">--</span></div>
    <div id="h-rec" class="hud"><span id="recdot">&#9679;</span> REC <span id="clock"></span></div>
  </div>
</div>

<nav id="nav"><a id="lookLink" href="/look">Head tracking</a><a href="/vr">VR mode</a><a href="/settings">Settings</a></nav>
<div id="zoombar" class="hidden">
  <button id="zin">+</button>
  <div id="zoomval">1.0x</div>
  <button id="zout">&minus;</button>
</div>
<div id="rotatehint">Turn your phone sideways for a bigger picture</div>
<div id="controls">
  <button data-view="driver">DRIVER</button>
  <button data-view="gunner">GUNNER</button>
  <button data-view="binos">BINOS</button>
  <button data-view="clear">CLEAR</button>
  <button data-toggle="hud">HUD</button>
  <button data-toggle="film">FILM</button>
</div>

<script>
  // Head tracking needs the secure (https) version of the page, and starts
  // in the same overlay mode as this page
  function updateLookLink(){
    document.getElementById('lookLink').href = 'https://' + location.hostname + ':8443/look' +
      '?view=' + state.view + '&hud=' + (state.hud ? 1 : 0) + '&film=' + (state.film ? 1 : 0) +
      '&zoom=' + (state.zoom || 1.5);
  }

  // ---- Keep the picture 4:3 and as large as the screen allows ----
  var stage = document.getElementById('stage');
  function fit(){
    var W = window.innerWidth, H = window.innerHeight, w, h;
    var portrait = H > W;
    var body = document.body;
    var controls = document.getElementById('controls');
    var zoombar = document.getElementById('zoombar');
    var hint = document.getElementById('rotatehint');

    if (portrait) { w = W; h = W * 3 / 4; }
    else { w = W; h = H; if (w / h > 4 / 3) w = h * 4 / 3; else h = w * 3 / 4; }
    stage.style.width = Math.round(w) + 'px';
    stage.style.height = Math.round(h) + 'px';

    var sideRoom = (W - w) / 2;
    var side = !portrait && sideRoom >= 90;
    body.classList.toggle('portrait', portrait);
    body.classList.toggle('side', side);

    // reset anything set for a previous orientation
    var nav = document.getElementById('nav');
    controls.style.top = controls.style.width = nav.style.width = '';
    stage.style.marginTop = '';
    zoombar.style.top = zoombar.style.right = '';
    if (portrait) {
      var top = nav.getBoundingClientRect().bottom + 10;
      stage.style.marginTop = top + 'px';
      var y = top + h + 16;
      controls.style.top = y + 'px';
      y += controls.offsetHeight + 18;
      zoombar.style.top = y + 'px';
      hint.style.top = (y + 90) + 'px';
    } else if (side) {
      controls.style.width = Math.floor(Math.min(sideRoom, 150)) + 'px';
      nav.style.width = Math.floor(Math.min(sideRoom - 20, 170)) + 'px';
      zoombar.style.right = Math.max(6, Math.round((sideRoom - 64) / 2)) + 'px';
      // keep the zoom buttons below the top buttons on short screens
      var navBottom = nav.getBoundingClientRect().bottom + 12;
      var centreTop = H / 2 - 95;
      if (centreTop < navBottom) { zoombar.style.top = navBottom + 'px'; zoombar.style.marginTop = '0'; }
      else { zoombar.style.marginTop = ''; }
    }

    // Text sizes follow the picture size; short title on small screens
    var f = Math.max(11, Math.round(h * 0.032));
    var hud = document.querySelectorAll('.hud');
    for (var i = 0; i < hud.length; i++) hud[i].style.fontSize = f + 'px';
    document.getElementById('slitlabel').style.fontSize = Math.round(f * 0.9) + 'px';
    document.getElementById('h-title').innerHTML = w < 560
      ? 'PZKPFW VI &middot; TIGER' : 'PANZERKAMPFWAGEN VI &middot; TIGER';
  }
  fit(); window.addEventListener('resize', fit);

  // ---- Binocular zoom (done on the Pi by cropping the camera sensor) ----
  var ZOOM_STEPS = [1, 1.25, 1.5, 2, 2.5, 3, 4];
  function sendZoom(z){
    document.getElementById('zoomval').textContent = (Math.round(z * 100) / 100) + 'x';
    var x = new XMLHttpRequest();
    x.open('POST', '/api/zoom');
    x.setRequestHeader('Content-Type', 'application/json');
    x.onload = function(){
      try {
        var r = JSON.parse(x.responseText);
        document.getElementById('zoomval').textContent = (Math.round(r.zoom * 100) / 100) + 'x';
      } catch(e) {}
    };
    x.send(JSON.stringify({zoom: z}));
  }
  function stepZoom(dir){
    var cur = state.zoom || 1.5, next = cur, i;
    if (dir > 0) {
      for (i = 0; i < ZOOM_STEPS.length; i++) if (ZOOM_STEPS[i] > cur) { next = ZOOM_STEPS[i]; break; }
    } else {
      for (i = ZOOM_STEPS.length - 1; i >= 0; i--) if (ZOOM_STEPS[i] < cur) { next = ZOOM_STEPS[i]; break; }
    }
    state.zoom = next;
    save(); sendZoom(state.zoom); wake();
  }

  // ---- Saved settings (kept per device; falls back to defaults) ----
  var state = {view:'driver', hud:true, film:true};
  try { var s = JSON.parse(localStorage.getItem('picamOverlay')); if (s) state = s; } catch(e) {}
  function save(){ try { localStorage.setItem('picamOverlay', JSON.stringify(state)); } catch(e) {} updateLookLink(); }

  function apply(){
    document.getElementById('driver').classList.toggle('hidden', state.view !== 'driver');
    document.getElementById('gunner').classList.toggle('hidden', state.view !== 'gunner');
    document.getElementById('binos').classList.toggle('hidden', state.view !== 'binos');
    document.getElementById('zoombar').classList.toggle('hidden', state.view !== 'binos');
    // Binoculars use the saved zoom; every other view goes back to the full picture
    sendZoom(state.view === 'binos' ? (state.zoom || 1.5) : 1);
    document.getElementById('hud').classList.toggle('hidden', !state.hud);
    document.getElementById('film').classList.toggle('hidden', !state.film);
    document.body.classList.toggle('film', state.film);
    Array.prototype.forEach.call(document.querySelectorAll('#controls button'), function(b){
      var on = b.dataset.view ? b.dataset.view === state.view : state[b.dataset.toggle];
      b.classList.toggle('on', !!on);
    });
  }
  Array.prototype.forEach.call(document.querySelectorAll('#controls button'), function(b){
    b.addEventListener('click', function(ev){
      ev.stopPropagation();
      if (b.dataset.view) state.view = b.dataset.view;
      else state[b.dataset.toggle] = !state[b.dataset.toggle];
      save(); apply(); wake();
    });
  });
  apply();
  updateLookLink();
  document.getElementById('zin').addEventListener('click', function(ev){ ev.stopPropagation(); stepZoom(1); });
  document.getElementById('zout').addEventListener('click', function(ev){ ev.stopPropagation(); stepZoom(-1); });

  // ---- Controls fade after 4 s; tap anywhere to bring them back ----
  var fadeTimer;
  function wake(){
    document.getElementById('controls').classList.remove('faded');
    document.getElementById('nav').classList.remove('faded');
    document.getElementById('zoombar').classList.remove('faded');
    clearTimeout(fadeTimer);
    fadeTimer = setTimeout(function(){
      var b = document.body.classList;
      if (b.contains('portrait') || b.contains('side')) return;
      document.getElementById('controls').classList.add('faded');
      document.getElementById('nav').classList.add('faded');
      document.getElementById('zoombar').classList.add('faded');
    }, 4000);
  }
  document.body.addEventListener('click', wake);
  wake();

  // ---- Film grain (drawn on the viewing device, not the Pi) ----
  var g = document.getElementById('grain'), gx = g.getContext('2d');
  var img = gx.createImageData(g.width, g.height);
  setInterval(function(){
    if (!state.film) return;
    var d = img.data;
    for (var i = 0; i < d.length; i += 4){
      var v = Math.random() * 255 | 0;
      d[i] = d[i+1] = d[i+2] = v; d[i+3] = 255;
    }
    gx.putImageData(img, 0, 0);
  }, 80);

  // ---- HUD clock ----
  function pad(n){ return (n < 10 ? '0' : '') + n; }
  function tick(){
    var t = new Date();
    document.getElementById('clock').textContent =
      pad(t.getHours()) + ':' + pad(t.getMinutes()) + ':' + pad(t.getSeconds());
  }
  tick(); setInterval(tick, 1000);

  // ---- HUD link strength: round-trip time to the Pi ----
  var barsEl = document.getElementById('bars');
  for (var i = 1; i <= 4; i++){
    var b = document.createElement('span'); b.className = 'bar';
    b.style.height = (0.3 * i) + 'em'; barsEl.appendChild(b);
  }
  function ping(){
    var t0 = Date.now();
    var x = new XMLHttpRequest();
    x.open('GET', '/api/ping?' + t0); x.timeout = 4000;
    x.onload = function(){
      var ms = Date.now() - t0;
      var n = ms < 60 ? 4 : ms < 150 ? 3 : ms < 400 ? 2 : 1;
      Array.prototype.forEach.call(barsEl.childNodes, function(b, i){ b.classList.toggle('on', i < n); });
      document.getElementById('lat').textContent = ms + 'ms';
    };
    x.onerror = x.ontimeout = function(){
      Array.prototype.forEach.call(barsEl.childNodes, function(b){ b.classList.remove('on'); });
      document.getElementById('lat').textContent = 'LOST';
    };
    x.send();
  }
  ping(); setInterval(ping, 3000);
</script>
</body></html>
"""

LOOK_PAGE = """<!DOCTYPE html>
<html><head><meta name="viewport" content="width=device-width,initial-scale=1">
<title>PiCam - Head tracking</title>
<style>
  html,body{margin:0;background:#111;color:#eee;font:16px sans-serif}
  html{height:100%;overflow-y:scroll}
  body{min-height:100%}
  #menu{padding-bottom:40px}
  /* A wide, easy-to-grab scroll bar for the headset pointer */
  ::-webkit-scrollbar{width:22px}
  ::-webkit-scrollbar-track{background:#1d1d1d}
  ::-webkit-scrollbar-thumb{background:#666;border-radius:11px;border:4px solid #1d1d1d}
  ::-webkit-scrollbar-thumb:hover{background:#c9b25a}
  body.locked{overflow:hidden}
  #menu{max-width:520px;margin:auto;padding:24px;text-align:center}
  h1{font-size:24px;margin:8px 0 6px}
  .small{color:#999;font-size:14px;line-height:1.4}
  button{display:block;width:100%;margin-top:14px;padding:16px;font-size:18px;border:0;
         border-radius:10px;background:#2b6cdf;color:#fff}
  button.alt{background:#333}
  button:disabled{opacity:.35}
  #angles{font:bold 30px "Courier New",monospace;margin:22px 0 4px;color:#e8e2c0}
  #status{margin-top:10px;color:#c9b25a;min-height:20px}
  #phone{display:none;position:fixed;top:0;left:0;width:100%;height:100%;background:#000}
  #phone canvas{position:absolute;top:0;left:0;width:100%;height:100%}
  #cam{position:fixed;width:2px;height:2px;opacity:.01;top:0;left:0}
  a{color:#7ab0ff}
  .backbtn{position:fixed;top:10px;left:10px;z-index:10;color:#fff;font:bold 18px sans-serif;
        background:#000b;padding:12px 18px;border:2px solid #999;border-radius:10px;
        text-decoration:none}
  .backbtn:hover,.backbtn:focus,.backbtn:active{background:#7a6a2a;border-color:#e8d27a}
  #menu{padding-top:70px}
  #bArm{font-weight:bold;letter-spacing:.05em}
  #bArm.safe{background:#2e6b3a}
  #bArm.armed{background:#c0282d}
  #bArm.nogpio{background:#444}
  #modes{display:grid;grid-template-columns:1fr 1fr 1fr;gap:8px;margin-top:16px}
  #modes button{margin:0;padding:12px 0;font:bold 15px sans-serif;background:#000;
        border:2px solid #777;border-radius:8px}
  #modes button.on{background:#7a6a2a;border-color:#c9b25a}
  #modes button:hover{border-color:#e8d27a}
</style></head>
<body>
<img id="cam" src="/stream.mjpg">
<a id="back" class="backbtn" href="#">&larr; Back</a>
<div id="menu">
  <h1>Head tracking</h1>
  <div class="small">The camera turns to follow your head.<br>
    <b>Fire:</b> trigger (only when ARMED).<br>
    <b>Zoom:</b> click the top / bottom of the touchpad (or swipe up / down).<br>
    <b>Change view:</b> click the right / left of the touchpad.<br>
    <b>Re-centre:</b> click the middle of the touchpad, looking straight ahead.<br>
    <b>Leave VR:</b> hold the middle of the touchpad for 2 seconds, or press Back.<br>
    Phone in a headset: tap to re-centre, double-tap to change view.</div>
  <button id="bArm" class="safe">SAFE - tap to ARM</button>
  <div id="modes">
    <button data-view="driver">DRIVER</button><button data-view="gunner">GUNNER</button>
    <button data-view="binos">BINOS</button><button data-view="clear">CLEAR</button>
    <button data-toggle="hud">HUD</button><button data-toggle="film">FILM</button>
  </div>
  <div id="angles">L/R 0&deg; &nbsp; U/D 0&deg;</div>
  <div id="servo" class="small">Checking servos...</div>
  <button id="bHeadset" disabled>Start VR (Oculus Go)</button>
  <button id="bPhone" class="alt">Phone in a headset (Gear VR)</button>
  <button id="bTest" class="alt">Test: show head angles only</button>
  <div id="status"></div>
</div>
<div id="phone"><canvas id="pc"></canvas>
  <a id="phoneBack" href="#" style="position:absolute;top:10px;left:10px;z-index:5;color:#fff;
     font:bold 18px sans-serif;background:#000b;padding:12px 18px;border:2px solid #999;
     border-radius:10px;text-decoration:none">&larr; Back</a></div>

<script>
var cam = document.getElementById('cam');
var statusEl = document.getElementById('status');
var anglesEl = document.getElementById('angles');
var sendServos = true;               // false in test mode
var yaw0 = 0, pitch0 = 0, lastYaw = 0, lastPitch = 0, recentreNext = false;
document.getElementById('back').href = 'http://' + location.hostname + ':8000/';

function say(t){ statusEl.textContent = t; }
function deg(r){ return r * 180 / Math.PI; }

// ---- Head direction from an orientation quaternion (x, y, z, w) ----
// Forward is -Z; returns [yaw right +, pitch up +] in degrees.
function anglesFromQuat(x, y, z, w){
  var fx = -2 * (x * z + w * y);
  var fy = -2 * (y * z - w * x);
  var fz = -(1 - 2 * (x * x + y * y));
  var yaw = deg(Math.atan2(fx, -fz));
  var pitch = deg(Math.asin(Math.max(-1, Math.min(1, fy))));
  return [yaw, pitch];
}
function wrap(a){ while (a > 180) a -= 360; while (a < -180) a += 360; return a; }

// ---- Send head angles to the Pi (about 20 times a second) ----
var lastSend = 0, sending = false;
function report(yaw, pitch){
  if (recentreNext){ yaw0 = yaw; pitch0 = pitch; recentreNext = false; }
  lastYaw = wrap(yaw - yaw0); lastPitch = pitch - pitch0;
  var now = Date.now();
  if (now - lastSend < 50 || sending) return;
  lastSend = now;
  anglesEl.innerHTML = 'L/R ' + Math.round(lastYaw) + '&deg; &nbsp; U/D ' + Math.round(lastPitch) + '&deg;';
  if (!sendServos) return;
  sending = true;
  var x = new XMLHttpRequest();
  x.open('POST', '/api/look');
  x.setRequestHeader('Content-Type', 'application/json');
  x.onloadend = function(){ sending = false; };
  x.send(JSON.stringify({yaw: lastYaw, pitch: lastPitch}));
}
function recentre(){ recentreNext = true; }

// ---- Servo status ----
(function(){
  var x = new XMLHttpRequest();
  x.open('GET', '/api/servo');
  x.onload = function(){
    try {
      var r = JSON.parse(x.responseText);
      document.getElementById('servo').textContent = r.enabled
        ? 'Servos ready' : 'Servos not set up yet - head angles still work';
      armed = !!r.armed; showArm(r.fire_ready);
    } catch(e) {}
  };
  x.send();
})();

// =================== WebGL picture drawing (shared) ===================
var gl, prog, tex, buf;
function setupGL(canvas, opts){
  gl = canvas.getContext('webgl', opts);
  var vs = 'attribute vec2 p; varying vec2 uv; uniform vec2 s;' +
           'void main(){ uv = vec2(p.x*0.5+0.5, 0.5-p.y*0.5); gl_Position = vec4(p*s, 0.0, 1.0); }';
  var fs = 'precision mediump float; varying vec2 uv; uniform sampler2D t;' +
           'void main(){ gl_FragColor = texture2D(t, uv); }';
  function sh(type, src){ var o = gl.createShader(type); gl.shaderSource(o, src); gl.compileShader(o); return o; }
  prog = gl.createProgram();
  gl.attachShader(prog, sh(gl.VERTEX_SHADER, vs));
  gl.attachShader(prog, sh(gl.FRAGMENT_SHADER, fs));
  gl.linkProgram(prog);
  buf = gl.createBuffer();
  gl.bindBuffer(gl.ARRAY_BUFFER, buf);
  gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([-1,-1, 1,-1, -1,1, 1,1]), gl.STATIC_DRAW);
  tex = gl.createTexture();
  gl.bindTexture(gl.TEXTURE_2D, tex);
  gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR);
  gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
  gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
  gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
}
// =================== Overlays inside head tracking ===================
// Starts with the mode chosen on the camera page (passed in the link).
var ov = {view: 'driver', hud: true, film: true, zoom: 1.5};
(function(){
  var q = location.search.replace(/^\\?/, '').split('&');
  for (var i = 0; i < q.length; i++){
    var kv = q[i].split('=');
    if (kv[0] === 'view' && /^(driver|gunner|binos|clear)$/.test(kv[1])) ov.view = kv[1];
    if (kv[0] === 'hud') ov.hud = kv[1] === '1';
    if (kv[0] === 'film') ov.film = kv[1] === '1';
    if (kv[0] === 'zoom' && parseFloat(kv[1])) ov.zoom = parseFloat(kv[1]);
  }
})();
var VIEWS = ['driver', 'gunner', 'binos', 'clear'];
var modeBanner = '', modeBannerUntil = 0;

function setZoomForView(){
  if (ov.view === 'binos') htZoom = ov.zoom;      // binoculars start at their own zoom
  sendHtZoom();
}
function showModeButtons(){
  var bs = document.querySelectorAll('#modes button');
  for (var i = 0; i < bs.length; i++){
    var b = bs[i], on = b.getAttribute('data-view') ? b.getAttribute('data-view') === ov.view
                                                    : ov[b.getAttribute('data-toggle')];
    b.className = on ? 'on' : '';
  }
}
function nextView(){
  ov.view = VIEWS[(VIEWS.indexOf(ov.view) + 1) % VIEWS.length];
  modeBanner = ov.view.toUpperCase(); modeBannerUntil = Date.now() + 1500;
  setZoomForView(); showModeButtons();
}

// Layers that never change are drawn once into their own canvases
function layer(){ var c = document.createElement('canvas'); c.width = 640; c.height = 480; return c; }
var L = {};
(function buildLayers(){
  var c, x;
  // Driver: armour plate with a glass vision slit
  c = L.driver = layer(); x = c.getContext('2d');
  x.fillStyle = '#15150f'; x.beginPath(); x.rect(0, 0, 640, 480);
  x.rect(64, 158, 512, 134); x.fill('evenodd');
  x.fillStyle = 'rgba(55,75,45,0.25)'; x.fillRect(64, 158, 512, 134);
  x.strokeStyle = '#3a3a30'; x.lineWidth = 5; x.strokeRect(64, 158, 512, 134);
  x.fillStyle = '#4a4a3e';
  for (var ry = 40; ry < 480; ry += 64) for (var rx = 40; rx < 640; rx += 64)
    if (ry < 150 || ry > 300) { x.beginPath(); x.arc(rx, ry, 4, 0, 7); x.fill(); }
  x.fillStyle = '#8a8a70'; x.font = '16px Courier New, monospace'; x.textAlign = 'center';
  x.fillText('F A H R E R S E H K L A P P E', 320, 322);

  // Gunner: round sight and TZF 9b aiming marks
  c = L.gunner = layer(); x = c.getContext('2d');
  x.fillStyle = '#050505'; x.beginPath(); x.rect(0, 0, 640, 480);
  x.arc(320, 240, 205, 0, Math.PI * 2, true); x.fill('evenodd');
  x.strokeStyle = '#000'; x.lineWidth = 3.5; x.lineJoin = 'miter';
  function tri(cx, h, w){ x.beginPath(); x.moveTo(cx - w, 281.6); x.lineTo(cx, 281.6 - h); x.lineTo(cx + w, 281.6); x.stroke(); }
  tri(320, 41.6, 19.2);
  [-64, 64, -128, 128].forEach(function(d){ tri(320 + d, 20.8, 9.6); });
  x.beginPath(); x.moveTo(320, 297.6); x.lineTo(320, 371.2); x.stroke();
  x.lineWidth = 2.4;
  x.beginPath(); x.moveTo(264, 112); x.lineTo(264, 208); x.stroke();
  [112, 136, 160, 184, 208].forEach(function(y, i){
    var w = i % 2 ? 6.4 : 9.6; x.beginPath(); x.moveTo(264 - w, y); x.lineTo(264 + w, y); x.stroke();
  });
  x.fillStyle = '#000'; x.font = '14px Courier New, monospace';
  x.fillText('20', 280, 117); x.fillText('10', 280, 165); x.fillText('0', 280, 213);
  x.fillText('TZF 9b', 290, 400);

  // Binoculars: two soft-edged eyepieces and range scale
  var m = layer(), mx = m.getContext('2d');
  mx.fillStyle = '#060606'; mx.fillRect(0, 0, 640, 480);
  mx.globalCompositeOperation = 'destination-out';
  mx.beginPath(); mx.arc(237, 240, 160, 0, 7); mx.arc(403, 240, 160, 0, 7); mx.fill();
  c = L.binos = layer(); x = c.getContext('2d');
  try { x.filter = 'blur(9px)'; } catch(e) {}
  x.drawImage(m, 0, 0); x.filter = 'none';
  x.strokeStyle = '#000'; x.lineWidth = 2.6;
  x.beginPath(); x.moveTo(208, 240); x.lineTo(432, 240); x.stroke();
  [208, 230, 253, 275, 298, 342, 365, 387, 410, 432].forEach(function(px, i){
    var h = i % 2 ? 5 : 8; x.beginPath(); x.moveTo(px, 240 - h); x.lineTo(px, 240 + h); x.stroke();
  });
  x.lineWidth = 3.2; x.beginPath(); x.moveTo(309, 240); x.lineTo(320, 224); x.lineTo(331, 240); x.stroke();
  x.lineWidth = 2.6; x.beginPath(); x.moveTo(320, 256); x.lineTo(320, 320); x.stroke();
  [272, 288, 304].forEach(function(y){ x.beginPath(); x.moveTo(312, y); x.lineTo(328, y); x.stroke(); });
  x.fillStyle = '#9a9478'; x.font = '16px Courier New, monospace'; x.textAlign = 'center';
  x.fillText('DF 6x30', 320, 430);

  // Film: darkened corners, plus a grain tile
  c = L.vignette = layer(); x = c.getContext('2d');
  var g = x.createRadialGradient(320, 240, 200, 320, 240, 420);
  g.addColorStop(0, 'rgba(0,0,0,0)'); g.addColorStop(1, 'rgba(0,0,0,0.75)');
  x.fillStyle = g; x.fillRect(0, 0, 640, 480);
  c = L.grain = document.createElement('canvas'); c.width = 160; c.height = 120;
  x = c.getContext('2d'); var id = x.createImageData(160, 120);
  for (var i = 0; i < id.data.length; i += 4){
    var v = Math.random() * 255 | 0; id.data[i] = id.data[i+1] = id.data[i+2] = v; id.data[i+3] = 255;
  }
  x.putImageData(id, 0, 0);
})();

function pad2(n){ return (n < 10 ? '0' : '') + n; }
function drawOverlays(c){
  if (ov.film){
    c.globalAlpha = 0.13; c.globalCompositeOperation = 'overlay';
    c.drawImage(L.grain, -Math.random() * 40, -Math.random() * 30, 720, 540);
    c.globalAlpha = 1; c.globalCompositeOperation = 'source-over';
    c.drawImage(L.vignette, 0, 0);
  }
  if (ov.view !== 'clear') c.drawImage(L[ov.view], 0, 0);
  if (ov.hud){
    c.fillStyle = '#e8e2c0'; c.font = 'bold 20px Courier New, monospace';
    c.shadowColor = '#000'; c.shadowBlur = 4;
    c.textAlign = 'center'; c.fillText('PZKPFW VI \u00b7 TIGER', 320, 32);
    var t = new Date();
    c.textAlign = 'right';
    var rec = 'REC ' + pad2(t.getHours()) + ':' + pad2(t.getMinutes()) + ':' + pad2(t.getSeconds());
    c.fillText(rec, 620, 462);
    if (t.getMilliseconds() < 500){
      c.fillStyle = '#e03030'; c.beginPath();
      c.arc(620 - c.measureText(rec).width - 14, 455, 6, 0, 7); c.fill();
    }
    c.shadowBlur = 0;
  }
  if (Date.now() < modeBannerUntil){
    c.fillStyle = 'rgba(0,0,0,0.6)'; c.fillRect(220, 60, 200, 46);
    c.fillStyle = '#e8d27a'; c.font = 'bold 28px Courier New, monospace'; c.textAlign = 'center';
    c.fillText(modeBanner, 320, 93);
  }
}

// =================== Zoom from the controller touchpad ===================
var ZSTEPS = [1, 1.25, 1.5, 2, 2.5, 3, 4];
var htZoom = ov.view === 'binos' ? ov.zoom : 1;
function sendHtZoom(){
  var x = new XMLHttpRequest();
  x.open('POST', '/api/zoom');
  x.setRequestHeader('Content-Type', 'application/json');
  x.send(JSON.stringify({zoom: htZoom}));
}
function zoomStep(dir){
  var next = htZoom, i;
  if (dir > 0){ for (i = 0; i < ZSTEPS.length; i++) if (ZSTEPS[i] > htZoom){ next = ZSTEPS[i]; break; } }
  else { for (i = ZSTEPS.length - 1; i >= 0; i--) if (ZSTEPS[i] < htZoom){ next = ZSTEPS[i]; break; } }
  htZoom = next;
  if (ov.view === 'binos') ov.zoom = htZoom;
  modeBanner = 'ZOOM ' + (Math.round(htZoom * 100) / 100) + 'x'; modeBannerUntil = Date.now() + 1200;
  sendHtZoom();
}
function prevView(){
  ov.view = VIEWS[(VIEWS.indexOf(ov.view) + VIEWS.length - 1) % VIEWS.length];
  modeBanner = ov.view.toUpperCase(); modeBannerUntil = Date.now() + 1500;
  setZoomForView(); showModeButtons();
}

// Touchpad (Up on the pad is a negative y value):
//   click top / bottom   = zoom in / out   (or swipe up / down)
//   click right / left   = next / previous view
//   click middle         = re-centre;  hold middle 2 s = leave VR
var exitVR = null;                                 // set when a VR session starts
var pad = {pressed: false, touched: false, y0: 0, y: 0, clicked: false,
           region: '', downAt: 0, held: false};
function padRegion(x, y){
  if (Math.abs(y) > 0.4 && Math.abs(y) >= Math.abs(x)) return y < 0 ? 'up' : 'down';
  if (Math.abs(x) > 0.4) return x > 0 ? 'right' : 'left';
  return 'middle';
}
function handlePad(x, y, touched, pressed){
  var now = Date.now();
  if (pressed && !pad.pressed){                    // click started
    pad.region = padRegion(x, y); pad.downAt = now; pad.held = false; pad.clicked = true;
    if (pad.region === 'up') zoomStep(1);
    else if (pad.region === 'down') zoomStep(-1);
    else if (pad.region === 'right') nextView();
    else if (pad.region === 'left') prevView();
  }
  if (pressed && pad.region === 'middle' && !pad.held && now - pad.downAt >= 2000){
    pad.held = true;                               // held 2 s: leave VR
    if (exitVR) exitVR();
  }
  if (!pressed && pad.pressed && pad.region === 'middle' && !pad.held) recentre();
  if (touched && !pad.touched){ pad.y0 = y; pad.clicked = false; }   // finger down
  if (touched) pad.y = y;
  if (!touched && pad.touched && !pad.clicked){     // finger lifted: was it a swipe?
    var d = pad.y - pad.y0;
    if (d < -0.6) zoomStep(1); else if (d > 0.6) zoomStep(-1);
  }
  pad.pressed = pressed; pad.touched = touched;
}
function padFromGamepad(gp, pressIndex){
  if (!gp || !gp.axes || gp.axes.length < 2) return;
  var b = gp.buttons[pressIndex] || {};
  var x = gp.axes[0], y = gp.axes[1];
  var touched = !!(b.touched || b.pressed || Math.abs(x) > 0.02 || Math.abs(y) > 0.02);
  handlePad(x, y, touched, !!b.pressed);
}

// =================== Fire ===================
var armed = false, flashStart = 0;
function showArm(fireReady){
  var b = document.getElementById('bArm');
  if (fireReady === false){ b.className = 'nogpio'; b.textContent = 'Fire pin not available'; return; }
  b.className = armed ? 'armed' : 'safe';
  b.textContent = armed ? 'ARMED - tap for SAFE' : 'SAFE - tap to ARM';
}
function fire(){
  if (!sendServos){                                // test mode: flash only
    flashStart = Date.now(); modeBanner = 'TEST FIRE'; modeBannerUntil = Date.now() + 800;
    return;
  }
  var x = new XMLHttpRequest();
  x.open('POST', '/api/fire');
  x.setRequestHeader('Content-Type', 'application/json');
  x.onload = function(){
    try {
      var r = JSON.parse(x.responseText);
      armed = r.armed;
      if (r.result === 'fired') flashStart = Date.now();
      else if (r.result === 'safe'){ modeBanner = 'SAFE'; modeBannerUntil = Date.now() + 1000; }
      else if (r.result === 'no-gpio'){ modeBanner = 'NO FIRE PIN'; modeBannerUntil = Date.now() + 1200; }
    } catch(e) {}
  };
  x.send('{}');
}
// White flash: full white for a moment, then fades back to the picture
function drawFlash(c){
  var t = Date.now() - flashStart;
  if (t > 280) return;
  c.fillStyle = 'rgba(255,255,255,' + (t < 70 ? 1 : 1 - (t - 70) / 210) + ')';
  c.fillRect(0, 0, 640, 480);
}

// Trigger / tap: one press re-centres, two quick presses change the view
var lastPress = 0;
function pressed(){
  var now = Date.now();
  if (now - lastPress < 400){ nextView(); lastPress = 0; }
  else { recentre(); lastPress = now; }
}

// The picture is copied into a small canvas first, so the overlays (and the
// head angles in test mode) are drawn on top of it inside the headset.
var frameCanvas = document.createElement('canvas');
frameCanvas.width = 640; frameCanvas.height = 480;
var fctx = frameCanvas.getContext('2d');
function composeFrame(){
  if (!cam.naturalWidth) return false;
  try {
    if (ov.film) fctx.filter = 'sepia(.45) contrast(1.15) saturate(.7) brightness(.95)';
    fctx.drawImage(cam, 0, 0, 640, 480);
    fctx.filter = 'none';
  } catch(e) { return false; }
  drawOverlays(fctx);
  if (!sendServos){
    fctx.fillStyle = 'rgba(0,0,0,0.6)'; fctx.fillRect(0, 400, 640, 80);
    fctx.fillStyle = '#e8e2c0'; fctx.font = 'bold 36px Courier New, monospace';
    fctx.textAlign = 'center';
    fctx.fillText('L/R ' + Math.round(lastYaw) + '\u00b0   U/D ' + Math.round(lastPitch) + '\u00b0', 320, 452);
  }
  drawFlash(fctx);
  return true;
}
function uploadFrame(){
  if (!composeFrame()) return;
  gl.bindTexture(gl.TEXTURE_2D, tex);
  try { gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGB, gl.RGB, gl.UNSIGNED_BYTE, frameCanvas); } catch(e) {}
}
// Draw the camera picture in the middle of one eye's view (fixed to your face)
function drawEye(x, y, w, h){
  gl.viewport(x, y, w, h);
  gl.useProgram(prog);
  gl.bindBuffer(gl.ARRAY_BUFFER, buf);
  var loc = gl.getAttribLocation(prog, 'p');
  gl.enableVertexAttribArray(loc);
  gl.vertexAttribPointer(loc, 2, gl.FLOAT, false, 0, 0);
  var sx = 0.8, sy = sx * (w / h) * 3 / 4;        // keep the picture 4:3
  if (sy > 0.8){ sy = 0.8; sx = sy * (h / w) * 4 / 3; }
  gl.uniform2f(gl.getUniformLocation(prog, 's'), sx, sy);
  gl.drawArrays(gl.TRIANGLE_STRIP, 0, 4);
}

// =================== Oculus Go: WebXR, or older WebVR ===================
var vrDisplay = null;
function headsetSupported(cb){
  if (navigator.xr && navigator.xr.isSessionSupported){
    navigator.xr.isSessionSupported('immersive-vr').then(function(ok){
      cb(ok ? 'xr' : null);
    }).catch(function(){ cb(null); });
  } else if (navigator.getVRDisplays){
    navigator.getVRDisplays().then(function(d){
      if (d.length){ vrDisplay = d[0]; cb('webvr'); } else cb(null);
    }).catch(function(){ cb(null); });
  } else cb(null);
}

function startXR(){
  var canvas = document.createElement('canvas');
  setupGL(canvas, {xrCompatible: true});
  navigator.xr.requestSession('immersive-vr').then(function(session){
    session.updateRenderState({baseLayer: new XRWebGLLayer(session, gl)});
    session.addEventListener('selectstart', fire);         // trigger = fire
    exitVR = function(){ session.end(); };
    session.addEventListener('end', function(){ say('VR ended'); });
    session.requestReferenceSpace('local').then(function(space){
      recentre();
      session.requestAnimationFrame(function frame(t, f){
        session.requestAnimationFrame(frame);
        for (var s = 0; s < session.inputSources.length; s++){
          var src = session.inputSources[s];
          if (src.gamepad) padFromGamepad(src.gamepad, src.gamepad.mapping === 'xr-standard' ? 2 : 0);
        }
        var pose = f.getViewerPose(space);
        var layer = session.renderState.baseLayer;
        gl.bindFramebuffer(gl.FRAMEBUFFER, layer.framebuffer);
        gl.clearColor(0, 0, 0, 1); gl.clear(gl.COLOR_BUFFER_BIT);
        if (!pose) return;
        var o = pose.transform.orientation;
        var a = anglesFromQuat(o.x, o.y, o.z, o.w);
        report(a[0], a[1]);
        uploadFrame();
        for (var i = 0; i < pose.views.length; i++){
          var v = layer.getViewport(pose.views[i]);
          drawEye(v.x, v.y, v.width, v.height);
        }
      });
    });
  }).catch(function(e){ say('Could not start VR: ' + e.message); });
}

function startWebVR(){
  var canvas = document.createElement('canvas');
  var le = vrDisplay.getEyeParameters('left'), re = vrDisplay.getEyeParameters('right');
  canvas.width = le.renderWidth + re.renderWidth;
  canvas.height = Math.max(le.renderHeight, re.renderHeight);
  document.body.appendChild(canvas);
  setupGL(canvas, {});
  var fd = new VRFrameData();
  window.addEventListener('vrdisplayactivate', recentre);
  exitVR = function(){ vrDisplay.exitPresent(); };
  var trigWas = false;
  vrDisplay.requestPresent([{source: canvas}]).then(function(){
    recentre();
    vrDisplay.requestAnimationFrame(function frame(){
      vrDisplay.requestAnimationFrame(frame);
      vrDisplay.getFrameData(fd);
      var pads = navigator.getGamepads ? navigator.getGamepads() : [];
      for (var g = 0; g < pads.length; g++) if (pads[g] && pads[g].axes.length >= 2){
        padFromGamepad(pads[g], 0);                       // Go: button 0 = touchpad
        var trig = !!(pads[g].buttons[1] && pads[g].buttons[1].pressed);   // button 1 = trigger
        if (trig && !trigWas) fire();
        trigWas = trig; break;
      }
      var o = fd.pose && fd.pose.orientation;
      if (o) { var a = anglesFromQuat(o[0], o[1], o[2], o[3]); report(a[0], a[1]); }
      gl.bindFramebuffer(gl.FRAMEBUFFER, null);
      gl.clearColor(0, 0, 0, 1); gl.clear(gl.COLOR_BUFFER_BIT);
      uploadFrame();
      var hw = canvas.width / 2;
      drawEye(0, 0, hw, canvas.height);
      drawEye(hw, 0, hw, canvas.height);
      vrDisplay.submitFrame();
    });
  }).catch(function(e){ say('Could not start VR: ' + e.message); });
}

// =================== Phone in a headset (motion sensors) ===================
// Same maths as three.js DeviceOrientationControls
function qMul(a, b){
  return [a[3]*b[0] + a[0]*b[3] + a[1]*b[2] - a[2]*b[1],
          a[3]*b[1] - a[0]*b[2] + a[1]*b[3] + a[2]*b[0],
          a[3]*b[2] + a[0]*b[1] - a[1]*b[0] + a[2]*b[3],
          a[3]*b[3] - a[0]*b[0] - a[1]*b[1] - a[2]*b[2]];
}
function phoneQuat(alpha, beta, gamma, orient){
  var X = beta / 2, Y = alpha / 2, Z = -gamma / 2;       // Euler order YXZ
  var c1 = Math.cos(X), c2 = Math.cos(Y), c3 = Math.cos(Z);
  var s1 = Math.sin(X), s2 = Math.sin(Y), s3 = Math.sin(Z);
  var q = [s1*c2*c3 + c1*s2*s3, c1*s2*c3 - s1*c2*s3, c1*c2*s3 - s1*s2*c3, c1*c2*c3 + s1*s2*s3];
  q = qMul(q, [-Math.SQRT1_2, 0, 0, Math.SQRT1_2]);      // camera looks out of the back
  var h = -orient / 2;
  return qMul(q, [0, 0, Math.sin(h), Math.cos(h)]);       // allow for landscape
}
function startPhone(){
  var box = document.getElementById('phone'), pc = document.getElementById('pc');
  box.style.display = 'block';
  document.documentElement.style.overflow = 'hidden';   // no scrolling behind the view
  var ctx = pc.getContext('2d');
  function size(){ pc.width = window.innerWidth; pc.height = window.innerHeight; }
  size(); window.addEventListener('resize', size);
  var pb = document.getElementById('phoneBack'), pbTimer;
  function wakeBack(){
    pb.style.opacity = 1; pb.style.pointerEvents = 'auto';
    clearTimeout(pbTimer);
    pbTimer = setTimeout(function(){ pb.style.opacity = 0; pb.style.pointerEvents = 'none'; }, 4000);
  }
  pb.addEventListener('click', function(ev){
    ev.preventDefault(); ev.stopPropagation();
    var exit = document.exitFullscreen || document.webkitExitFullscreen;
    if (document.fullscreenElement || document.webkitFullscreenElement) { try { exit.call(document); } catch(e) {} }
    location.reload();                   // back to the head-tracking menu
  });
  wakeBack();
  box.addEventListener('click', function(){
    wakeBack();
    pressed();
    var el = document.documentElement;
    (el.requestFullscreen || el.webkitRequestFullscreen || function(){}).call(el);
    if (screen.orientation && screen.orientation.lock) screen.orientation.lock('landscape').catch(function(){});
  });
  window.addEventListener('deviceorientation', function(e){
    if (e.alpha === null) return;
    var o = (screen.orientation ? screen.orientation.angle : window.orientation) || 0;
    var r = Math.PI / 180;
    var q = phoneQuat(e.alpha * r, e.beta * r, e.gamma * r, o * r);
    var a = anglesFromQuat(q[0], q[1], q[2], q[3]);
    report(a[0], a[1]);
  });
  recentre();
  (function draw(){
    requestAnimationFrame(draw);
    ctx.fillStyle = '#000'; ctx.fillRect(0, 0, pc.width, pc.height);
    if (!composeFrame()) return;
    var hw = pc.width / 2, w = hw * 0.9, h = w * 3 / 4;
    if (h > pc.height * 0.9){ h = pc.height * 0.9; w = h * 4 / 3; }
    var y = (pc.height - h) / 2;
    try {
      ctx.drawImage(frameCanvas, (hw - w) / 2, y, w, h);
      ctx.drawImage(frameCanvas, hw + (hw - w) / 2, y, w, h);
    } catch(e) {}
  })();
}

// =================== Buttons ===================
document.getElementById('bArm').onclick = function(){
  var x = new XMLHttpRequest();
  x.open('POST', '/api/arm');
  x.setRequestHeader('Content-Type', 'application/json');
  x.onload = function(){ try { armed = JSON.parse(x.responseText).armed; showArm(); } catch(e) {} };
  x.send(JSON.stringify({armed: !armed}));
};
(function(){
  var bs = document.querySelectorAll('#modes button');
  for (var i = 0; i < bs.length; i++) bs[i].onclick = function(){
    var v = this.getAttribute('data-view'), t = this.getAttribute('data-toggle');
    if (v) ov.view = v; else ov[t] = !ov[t];
    setZoomForView(); showModeButtons();
  };
  showModeButtons();
})();
var mode = null;
headsetSupported(function(m){
  mode = m;
  var b = document.getElementById('bHeadset');
  if (m){ b.disabled = false; }
  else {
    b.textContent = 'VR mode not available in this browser';
    if (!window.isSecureContext) say('Open this page with https:// for VR mode');
  }
});
document.getElementById('bHeadset').onclick = function(){
  sendServos = true; sendHtZoom();
  if (mode === 'xr') startXR(); else if (mode === 'webvr') startWebVR();
};
document.getElementById('bPhone').onclick = function(){ sendServos = true; sendHtZoom(); startPhone(); };
document.getElementById('bTest').onclick = function(){
  sendServos = false;
  say('Test mode: servos are not moved');
  if (mode === 'xr') startXR(); else if (mode === 'webvr') startWebVR(); else startPhone();
};
</script>
</body></html>
"""

VR_PAGE = """<!DOCTYPE html>
<html><head><meta name="viewport" content="width=device-width,initial-scale=1">
<title>PiCam VR</title>
<style>
  html,body{margin:0;height:100%;background:#000;overflow:hidden}
  #wrap{display:flex;width:100%;height:100%}
  .eye{flex:1;display:flex;align-items:center;justify-content:center;overflow:hidden}
  .eye img,.eye canvas{max-width:100%;max-height:100%}
  #hint{position:fixed;bottom:10px;width:100%;text-align:center;
        color:#aaa;font:14px sans-serif}
  .back{position:fixed;top:10px;left:10px;z-index:10;color:#fff;font:bold 18px sans-serif;
        background:#000b;padding:12px 18px;border:2px solid #999;border-radius:10px;
        text-decoration:none;transition:opacity .4s}
  .back:hover,.back:focus,.back:active{background:#7a6a2a;border-color:#e8d27a}
  .back.faded{opacity:0;pointer-events:none}
</style></head>
<body>
<div id="wrap">
  <div class="eye"><img id="src" src="/stream.mjpg"></div>
  <div class="eye"><canvas id="right"></canvas></div>
</div>
<div id="hint">Rotate to landscape, then tap to go full screen</div>
<a id="back" class="back" href="/">&larr; Back</a>
<script>
  // Back: leave full screen, then return to the camera page
  const back = document.getElementById('back');
  back.addEventListener('click', (ev) => {
    ev.preventDefault(); ev.stopPropagation();
    const exit = document.exitFullscreen || document.webkitExitFullscreen;
    if (document.fullscreenElement || document.webkitFullscreenElement) {
      try { exit.call(document); } catch(e) {}
    }
    location.href = '/';
  });
  // The button fades after 4 seconds so it isn't in view; tap to bring it back
  let fadeTimer;
  function wake(){
    back.classList.remove('faded');
    clearTimeout(fadeTimer);
    fadeTimer = setTimeout(() => back.classList.add('faded'), 4000);
  }
  wake();
  const img = document.getElementById('src');
  const cv  = document.getElementById('right');
  const ctx = cv.getContext('2d');
  function draw(){
    if (img.naturalWidth){
      if (cv.width !== img.naturalWidth){
        cv.width = img.naturalWidth; cv.height = img.naturalHeight;
      }
      try { ctx.drawImage(img, 0, 0); } catch(e) {}
    }
    requestAnimationFrame(draw);
  }
  draw();
  document.body.addEventListener('click', () => {
    const el = document.documentElement;
    (el.requestFullscreen || el.webkitRequestFullscreen || (()=>{})).call(el);
    if (screen.orientation && screen.orientation.lock)
      screen.orientation.lock('landscape').catch(()=>{});
    document.getElementById('hint').style.display = 'none';
    wake();
  });
</script>
</body></html>
"""

SETTINGS_PAGE = """<!DOCTYPE html>
<html><head><meta name="viewport" content="width=device-width,initial-scale=1">
<title>PiCam Settings</title>
<style>
  body{margin:0;background:#111;color:#eee;font:16px sans-serif}
  main{max-width:480px;margin:auto;padding:16px}
  h1{font-size:22px;margin:4px 0 16px}
  h2{font-size:17px;margin:24px 0 8px;color:#aaa}
  .card{background:#1d1d1d;border-radius:10px;padding:14px}
  .mode{font-size:20px;font-weight:bold}
  .hotspot{color:#f0a030}.home{color:#4cc46a}.none{color:#e55}
  button{width:100%;padding:14px;margin-top:10px;font-size:16px;border:0;
         border-radius:8px;background:#2b6cdf;color:#fff}
  button.alt{background:#333}
  button:disabled{opacity:.4}
  input{width:100%;box-sizing:border-box;padding:12px;margin-top:8px;font-size:16px;
        border-radius:8px;border:1px solid #444;background:#000;color:#eee}
  .net{display:flex;justify-content:space-between;padding:12px;border-bottom:1px solid #333;
       cursor:pointer}
  .net:last-child{border:0}
  #msg{display:none;margin-top:16px;padding:14px;border-radius:10px;background:#263a26;
       line-height:1.4}
  a{color:#7ab0ff}
  .small{color:#999;font-size:14px}
</style></head>
<body><main>
<h1>PiCam Settings</h1>
<div class="card">
  <div class="small">Currently</div>
  <div id="mode" class="mode">...</div>
  <div id="detail" class="small"></div>
  <button id="bHot" onclick="setMode('hotspot')">Use PiCam hotspot</button>
  <button id="bHome" class="alt" onclick="setMode('home')">Use home Wi-Fi</button>
  <div id="dhcpwarn" class="small" style="display:none;color:#e55;margin-top:10px">
    The hotspot needs one extra program. On home Wi-Fi, run:
    <b>sudo apt install -y dnsmasq-base</b></div>
</div>

<h2>Start-up network</h2>
<div class="card">
  <div class="small">Which network the Pi uses when it's switched on.</div>
  <button id="sHot" onclick="setStartup('hotspot')">PiCam hotspot (standalone)</button>
  <button id="sHome" class="alt" onclick="setStartup('home')">Home Wi-Fi (for updates)</button>
  <div id="sinfo" class="small" style="margin-top:10px"></div>
</div>

<h2>Join a Wi-Fi network</h2>
<div class="card">
  <div id="nets" class="small">Tap Scan to look for networks</div>
  <button class="alt" onclick="scan()">Scan</button>
  <input id="ssid" placeholder="Network name">
  <input id="pass" placeholder="Password" type="password">
  <button onclick="join()">Join network</button>
</div>

<h2>Pi software</h2>
<div class="card">
  <div class="small">Installed version</div>
  <div id="pver" class="mode">...</div>
  <div id="pinfo" class="small">Updates come from the pi folder in your GitHub repository.
    The Pi must be on home Wi-Fi.</div>
  <button class="alt" id="bCheck" onclick="checkPi()">Check for update</button>
  <button id="bInstall" style="display:none;background:#2e9e4f" onclick="installPi()">Install update</button>
</div>

<div id="msg"></div>
<p><a href="/">&larr; Back to camera</a></p>
</main>
<script>
const HS = "__HOTSPOT__";
async function status(){
  try{
    const s = await (await fetch('/api/status')).json();
    const m = document.getElementById('mode');
    m.className = 'mode ' + s.mode;
    m.textContent = s.mode==='hotspot' ? 'PiCam hotspot'
                  : s.mode==='home' ? 'Home Wi-Fi: ' + s.network : 'Not connected';
    document.getElementById('detail').textContent =
      (s.ip ? 'IP ' + s.ip : '') + (s.saved.length ? ' | Saved: ' + s.saved.join(', ') : '');
    document.getElementById('bHot').disabled  = s.mode==='hotspot';
    document.getElementById('bHome').disabled = s.mode==='home' || !s.saved.length;
    document.getElementById('dhcpwarn').style.display = s.dhcp ? 'none' : 'block';
    const sh = document.getElementById('sHot'), so = document.getElementById('sHome');
    sh.style.background = s.startup==='hotspot' ? '#2b6cdf' : '#333';
    so.style.background = s.startup==='home' ? '#2b6cdf' : '#333';
    document.getElementById('sinfo').textContent = s.startup==='hotspot'
      ? 'Starts as the ' + HS + ' hotspot (10.42.0.1). If that ever fails, it joins home Wi-Fi instead.'
      : 'Starts on home Wi-Fi. If home Wi-Fi isn\\'t found within 2 minutes, it starts the ' + HS + ' hotspot.';
  }catch(e){}
}
function say(html){
  const m = document.getElementById('msg'); m.innerHTML = html; m.style.display='block';
  m.scrollIntoView({behavior:'smooth'});
}
async function post(url, body){
  return (await fetch(url,{method:'POST',headers:{'Content-Type':'application/json'},
                           body:JSON.stringify(body)})).json();
}
async function setStartup(mode){
  await post('/api/startup',{mode});
  status();
  say(mode==='hotspot'
    ? 'From the next switch-on, the Pi starts as the <b>'+HS+'</b> hotspot.'
    : 'From the next switch-on, the Pi starts on home Wi-Fi.');
}
async function setMode(mode){
  await post('/api/mode',{mode});
  if (mode==='hotspot')
    say('Switching to hotspot. In about 20 seconds, join the <b>'+HS+'</b> Wi-Fi ' +
        'and open <b>http://10.42.0.1:8000/</b>');
  else
    say('Switching to home Wi-Fi until the Pi is next switched off. Rejoin your home Wi-Fi and open ' +
        '<b>http://picam.local:8000/</b> (or the Pi\\'s IP).<br><br>' +
        'If home Wi-Fi isn\\'t in range, the <b>'+HS+'</b> hotspot comes back within a minute.');
}
async function scan(){
  const box = document.getElementById('nets');
  box.textContent = 'Scanning...';
  try{
    const nets = await (await fetch('/api/scan')).json();
    if (!nets.length){
      box.textContent = 'No networks found. While on the hotspot the Pi may not be ' +
                        'able to scan - just type the network name below.';
      return;
    }
    box.innerHTML = '';
    nets.forEach(n => {
      const d = document.createElement('div'); d.className='net';
      d.innerHTML = '<span></span><span class="small">' + n.signal + '%' +
                    (n.secure ? ' &#128274;' : '') + '</span>';
      d.firstChild.textContent = n.ssid;
      d.onclick = () => { document.getElementById('ssid').value = n.ssid;
                          document.getElementById('pass').focus(); };
      box.appendChild(d);
    });
  }catch(e){ box.textContent = 'Scan failed'; }
}
async function join(){
  const ssid = document.getElementById('ssid').value.trim();
  const password = document.getElementById('pass').value;
  if (!ssid){ say('Enter a network name first'); return; }
  await post('/api/join',{ssid,password});
  say('Joining <b>' + ssid.replace(/</g,'&lt;') + '</b>. Connect your phone to that ' +
      'network and open <b>http://picam.local:8000/</b><br><br>' +
      'If the name or password was wrong, the <b>'+HS+'</b> hotspot comes back within a minute.');
}
async function checkPi(){
  const info = document.getElementById('pinfo');
  const inst = document.getElementById('bInstall');
  info.textContent = 'Checking GitHub...';
  inst.style.display = 'none';
  try{
    const r = await (await fetch('/api/update/check')).json();
    if (!r.ok){ info.textContent = r.error; return; }
    document.getElementById('pver').textContent = r.current;
    if (r.available){
      info.textContent = 'Update available: ' + r.latest;
      inst.style.display = 'block';
    } else {
      info.textContent = 'Up to date.';
    }
  }catch(e){ info.textContent = 'Check failed'; }
}
async function installPi(){
  const info = document.getElementById('pinfo');
  document.getElementById('bInstall').style.display = 'none';
  info.textContent = 'Installing...';
  try{
    const r = await post('/api/update/install', {});
    if (!r.ok){ info.textContent = 'Update failed: ' + r.error; return; }
    info.textContent = 'Installed ' + r.version + '. Restarting - this page reloads in 20 seconds.';
    setTimeout(() => location.reload(), 20000);
  }catch(e){ info.textContent = 'Update failed'; }
}
fetch('/api/version').then(r => r.json()).then(r => {
  document.getElementById('pver').textContent = r.version;
}).catch(() => {});
status(); setInterval(status, 5000);
</script>
</body></html>
"""


# ============================ Camera streaming ===============================
class StreamingOutput(io.BufferedIOBase):
    def __init__(self):
        self.frame = None
        self.condition = Condition()

    def write(self, buf):
        with self.condition:
            self.frame = buf
            self.condition.notify_all()


class StreamingHandler(server.BaseHTTPRequestHandler):
    def _send(self, body, ctype="text/html; charset=utf-8", code=200):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _json(self, obj, code=200):
        self._send(json.dumps(obj), "application/json", code)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path in ("/", "/index.html"):
            self._send(NORMAL_PAGE)
        elif path == "/vr":
            self._send(VR_PAGE)
        elif path == "/look":
            self._send(LOOK_PAGE)
        elif path == "/api/servo":
            self._json({"enabled": servos.enabled,
                        "pan": round(servos.current[0], 1),
                        "tilt": round(servos.current[1], 1),
                        "armed": gun.is_armed(), "fire_ready": gun.method is not None})
        elif path == "/settings":
            self._send(SETTINGS_PAGE.replace("__HOTSPOT__", HOTSPOT_SSID))
        elif path == "/api/zoom":
            self._json({"zoom": zoom_level, "max": ZOOM_MAX})
        elif path == "/api/ping":
            self._send("ok", "text/plain")
        elif path == "/api/status":
            self._json(net_status())
        elif path == "/api/version":
            self._json({"version": local_version()})
        elif path == "/api/update/check":
            self._json(check_update())
        elif path == "/api/scan":
            self._json(scan_networks())
        elif path == "/stream.mjpg":
            self._stream()
        else:
            self.send_error(404)

    def do_POST(self):
        try:
            length = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(length) or b"{}")
        except (ValueError, json.JSONDecodeError):
            return self._json({"ok": False, "error": "bad request"}, 400)

        if self.path == "/api/mode":
            mode = body.get("mode")
            if mode == "hotspot":
                run_later(start_hotspot)
            elif mode == "home":
                run_later(go_home)
            else:
                return self._json({"ok": False, "error": "unknown mode"}, 400)
            self._json({"ok": True})
        elif self.path == "/api/startup":
            mode = body.get("mode")
            if mode not in ("hotspot", "home"):
                return self._json({"ok": False, "error": "unknown mode"}, 400)
            set_startup_mode(mode)
            self._json({"ok": True, "startup": mode})
        elif self.path == "/api/arm":
            gun.arm(body.get("armed"))
            self._json({"armed": gun.armed})
        elif self.path == "/api/fire":
            self._json({"result": gun.fire(), "armed": gun.armed})
        elif self.path == "/api/look":
            try:
                servos.look(body.get("yaw", 0), body.get("pitch", 0))
                self._json({"ok": True})
            except (TypeError, ValueError):
                self._json({"ok": False}, 400)
        elif self.path == "/api/zoom":
            try:
                self._json({"zoom": set_zoom(body.get("zoom", 1)), "max": ZOOM_MAX})
            except (TypeError, ValueError):
                self._json({"ok": False, "error": "bad zoom"}, 400)
        elif self.path == "/api/update/install":
            try:
                version = install_update()
                self._json({"ok": True, "version": version})
            except Exception as e:
                self._json({"ok": False, "error": str(e)})
        elif self.path == "/api/join":
            ssid = str(body.get("ssid", "")).strip()
            password = str(body.get("password", ""))
            if not ssid:
                return self._json({"ok": False, "error": "no ssid"}, 400)
            run_later(join_network, ssid, password)
            self._json({"ok": True})
        else:
            self.send_error(404)

    def _stream(self):
        self.send_response(200)
        self.send_header("Age", "0")
        self.send_header("Cache-Control", "no-cache, private")
        self.send_header("Pragma", "no-cache")
        self.send_header("Content-Type",
                         "multipart/x-mixed-replace; boundary=FRAME")
        self.end_headers()
        try:
            while True:
                with output.condition:
                    output.condition.wait()
                    frame = output.frame
                self.wfile.write(b"--FRAME\r\n")
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(frame)))
                self.end_headers()
                self.wfile.write(frame)
                self.wfile.write(b"\r\n")
        except Exception as e:
            logging.info("Client %s disconnected: %s", self.client_address, e)

    def log_message(self, fmt, *args):
        pass


class StreamingServer(socketserver.ThreadingMixIn, server.HTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def handle_error(self, request, client_address):
        # A browser closing a page mid-load isn't an error worth printing
        import sys
        if isinstance(sys.exc_info()[1], (BrokenPipeError, ConnectionResetError)):
            return
        super().handle_error(request, client_address)


class SecureServer(StreamingServer):
    """Same pages over https; the encryption handshake runs in each request's thread."""

    def __init__(self, addr, handler, ctx):
        super().__init__(addr, handler)
        self.ctx = ctx

    def finish_request(self, request, client_address):
        try:
            request = self.ctx.wrap_socket(request, server_side=True)
        except (ssl.SSLError, OSError):
            return
        try:
            self.RequestHandlerClass(request, client_address, self)
        finally:
            try:
                request.close()
            except OSError:
                pass


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(message)s", datefmt="%H:%M:%S")

    threading.Thread(target=network_startup, daemon=True).start()

    picam2 = Picamera2()
    camera = picam2
    config = picam2.create_video_configuration(
        main={"size": (WIDTH, HEIGHT)},
        controls={"FrameRate": FRAMERATE},
        sensor=pick_sensor_mode(picam2),
    )
    if FLIP:
        from libcamera import Transform
        config["transform"] = Transform(hflip=1, vflip=1)
    picam2.configure(config)

    output = StreamingOutput()
    picam2.start_recording(MJPEGEncoder(), FileOutput(output), quality=QUALITY)

    servos.start()
    gun.start()

    try:
        httpsd = SecureServer(("", SECURE_PORT), StreamingHandler, make_ssl_context())
        threading.Thread(target=httpsd.serve_forever, daemon=True).start()
        logging.info("Secure pages on port %d", SECURE_PORT)
    except Exception as e:
        logging.info("https not available: %s", e)

    try:
        httpd = StreamingServer(("", PORT), StreamingHandler)
        logging.info("PiCam running on port %d", PORT)
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        picam2.stop_recording()
