# UNO Q — Linux side (App Lab app). No ROS needed on the UNO Q.
# Acts like the old ESP32's Wi-Fi link:
#   TCP :9000  -> control/telemetry link to PC (JSON lines)
#   TCP :8888  -> raw LiDAR stream (same as ESP32 bridge)
import socket, threading, json, serial, os, glob, time, logging, sys
from arduino.app_utils import App, Bridge

log = logging.getLogger("imu")
log.setLevel(logging.INFO)
if not log.handlers:                      # ensure output reaches the captured app log (stdout)
    _h = logging.StreamHandler(sys.stdout)
    _h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s - %(name)s: %(message)s"))
    log.addHandler(_h)
    log.propagate = False

CTRL_PORT  = 9000
LIDAR_PORT = 8888
LIDAR_DEV  = os.environ.get("LIDAR_DEV", "/dev/ttyUSB0")   # falls back to auto-detect
# LD06/LD19 = 230400, YDLIDAR X4 = 128000, RPLIDAR A1 = 115200.
# If LIDAR_BAUD is not set, probe these and pick the one that shows the LD06 header (54 2C).
LIDAR_BAUD = int(os.environ["LIDAR_BAUD"]) if os.environ.get("LIDAR_BAUD") else None
# (baud, header) per sensor, tried in this order: YDLidar X2 (our sensor) first, then LD06/LD19.
PROBES = ((115200, b"\xaa\x55"), (230400, b"\x54\x2c"))

client = None
lock = threading.Lock()

# Telemetry is queued (latest value per message type) and written to the PC by its own thread.
# Bridge callbacks therefore never block on TCP: a slow or stalled PC can't starve the Bridge
# and make set_twist calls time out.
_tx_lock = threading.Lock()
_tx_pending = {}
_tx_event = threading.Event()

def send(obj):
    with _tx_lock:
        _tx_pending[obj["t"]] = obj
    _tx_event.set()

def tx_worker():
    global client
    while True:
        _tx_event.wait()
        with _tx_lock:
            batch = list(_tx_pending.values())
            _tx_pending.clear()
            _tx_event.clear()
        with lock: c = client
        if not c: continue
        try:
            c.sendall("".join(json.dumps(o) + "\n" for o in batch).encode())
        except OSError:
            with lock:
                if client is c: client = None

# MCU -> PC
_enc_lock = threading.Lock()
_enc_total = 0                 # cumulative "ticks" notifies since app start
_enc_l, _enc_r = 0.0, 0.0      # latest raw counters
def on_ticks(l, r):
    global _enc_total, _enc_l, _enc_r
    with _enc_lock:
        _enc_total += 1
        _enc_l, _enc_r = l, r
    send({"t": "ticks", "l": l, "r": r})

def enc_monitor():
    # 1 Hz heartbeat: always prints, so "no data" shows up as a line instead of silence.
    prev_total, prev_l, prev_r = 0, 0.0, 0.0
    while True:
        time.sleep(1.0)
        with _enc_lock:
            total, l, r = _enc_total, _enc_l, _enc_r
        n = total - prev_total
        if n == 0:
            print("[enc] NO ticks from MCU in last 1s (0 notify/s) — "
                  "sketch not sending/running or Bridge name mismatch", flush=True)
        else:
            print(f"[enc] l={l:.0f} r={r:.0f}  d l/r={l - prev_l:.0f}/{r - prev_r:.0f} "
                  f"ticks/s  ({n} notify/s)", flush=True)
        prev_total, prev_l, prev_r = total, l, r
_imu_t = 0.0
def on_imu(ax, ay, az, gz):
    global _imu_t
    now = time.time()
    if now - _imu_t >= 1.0:   # 1 Hz; sketch sends at 50 Hz, too fast to log every sample
        _imu_t = now
        print(f"[imu] ax={ax:+.2f} ay={ay:+.2f} az={az:+.2f} m/s^2  gz={gz:+.3f} rad/s", flush=True)
        log.info("ax=%+.2f ay=%+.2f az=%+.2f gz=%+.3f", ax, ay, az, gz)
    send({"t": "imu", "ax": ax, "ay": ay, "az": az, "gz": gz})
_imu_err_t = 0.0
def on_imu_err(n):
    global _imu_err_t
    now = time.time()
    if now - _imu_err_t >= 1.0:
        _imu_err_t = now
        print(f"[imu] MPU6050 not responding on I2C (0x68) — {n:.0f} consecutive failed reads",
              flush=True)
        log.warning("MPU6050 not responding on I2C (0x68), fails=%.0f", n)
Bridge.provide("ticks", on_ticks)
Bridge.provide("imu", on_imu)
Bridge.provide("imu_err", on_imu_err)

def mcu_call(name, *args):
    # A failed Bridge call (MCU busy / name mismatch / timeout) must never kill the
    # control thread, otherwise :9000 stays open (docker-proxy) but nothing is served.
    try:
        return Bridge.call(name, *args)
    except Exception as e:
        print(f"[ctrl] Bridge.call({name}{args}) failed: {type(e).__name__}: {e}", flush=True)

# Commands go to the MCU from a dedicated thread, keeping only the latest value per kind.
# A slow/timed-out Bridge call then never blocks the PC socket reader or queues stale twists.
_cmd_lock = threading.Lock()
_cmd_pending = {}                 # "twist" -> (x, z), "pos" -> (mm,)
_cmd_event = threading.Event()

def post_cmd(kind, *args):
    with _cmd_lock:
        _cmd_pending[kind] = args
    _cmd_event.set()

def cmd_worker():
    while True:
        _cmd_event.wait()
        with _cmd_lock:
            pending = dict(_cmd_pending)
            _cmd_pending.clear()
            _cmd_event.clear()
        if "twist" in pending:
            mcu_call("set_twist", *pending["twist"])
        if "pos" in pending:
            mcu_call("set_position", *pending["pos"])

def handle(m):
    t = m.get("t")
    if t == "twist":
        post_cmd("twist", float(m["x"]), float(m["z"]))
    elif t == "pos":
        post_cmd("pos", float(m["mm"]))
    else:
        print(f"[ctrl] ignored unknown message type {t!r}: {m}", flush=True)

# PC -> MCU
def ctrl_server():
    global client
    srv = socket.socket(); srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("0.0.0.0", CTRL_PORT)); srv.listen(1)
    while True:
        conn, addr = srv.accept()
        conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        conn.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        conn.settimeout(2.0)      # a stalled PC must not block the MCU->PC telemetry callbacks
        print(f"[ctrl] client {addr[0]} connected", flush=True)
        with lock: client = conn
        buf = b""
        last_logged, nmsg, t_rate = {}, 0, time.time()
        try:
            while True:
                try:
                    data = conn.recv(1024)
                except socket.timeout:
                    continue
                if not data: break
                buf += data
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    if not line.strip(): continue
                    try: m = json.loads(line)
                    except ValueError:
                        print(f"[ctrl] bad JSON: {line[:80]!r}", flush=True); continue
                    if not isinstance(m, dict):
                        print(f"[ctrl] not an object: {m!r}", flush=True); continue
                    # 10 Hz twists would flood the log: print on change, summarise otherwise.
                    key = json.dumps(m, sort_keys=True)
                    if key != last_logged.get(m.get("t")):
                        last_logged[m.get("t")] = key
                        print(f"[ctrl] recv from {addr[0]}: {m}", flush=True)
                    nmsg += 1
                    if time.time() - t_rate >= 5:
                        print(f"[ctrl] {nmsg / (time.time() - t_rate):.1f} msg/s from PC", flush=True)
                        nmsg, t_rate = 0, time.time()
                    try: handle(m)
                    except (KeyError, TypeError, ValueError) as e:
                        print(f"[ctrl] bad message {m}: {type(e).__name__}: {e}", flush=True)
        except OSError:
            pass
        with lock: client = None
        post_cmd("twist", 0.0, 0.0)       # stop on disconnect
        conn.close()
        print("[ctrl] client disconnected", flush=True)

# ---------------- LiDAR ----------------
def find_lidar_dev():
    if os.path.exists(LIDAR_DEV):
        return LIDAR_DEV
    for pat in ("/dev/serial/by-id/*", "/dev/ttyUSB*", "/dev/ttyACM*"):
        found = sorted(glob.glob(pat))
        if found:
            return found[0]
    return None

def open_lidar(dev):
    if LIDAR_BAUD:
        return serial.Serial(dev, LIDAR_BAUD, timeout=0.05), LIDAR_BAUD
    for baud, header in PROBES:
        ser = serial.Serial(dev, baud, timeout=0.05)
        ser.reset_input_buffer()
        t0, got = time.time(), b""
        while time.time() - t0 < 1.0 and len(got) < 512:
            got += ser.read(256)
        if got.count(header) >= 3:   # several headers, not one chance match
            print(f"[lidar] detected {'YDLidar X2' if baud == 115200 else 'LD06/LD19'} @ {baud}", flush=True)
            return ser, baud
        ser.close()
    # No known header at either baud (not spinning/powered): default to the X2 setting.
    return serial.Serial(dev, PROBES[0][0], timeout=0.05), PROBES[0][0]

lidar_client = None
lidar_lock = threading.Lock()

def lidar_reader():
    # Reads the LiDAR forever (independent of whether a PC is connected) and forwards
    # bytes to the connected PC. Logs the exact reason when no data flows.
    global lidar_client
    warned = None
    while True:
        dev = find_lidar_dev()
        if dev is None:
            if warned != "nodev":
                print("[lidar] no /dev/ttyUSB*/ttyACM* found. Check: LiDAR USB adapter plugged "
                      "into a USB *host* port (USB-C hub, not the PC cable), then restart the app "
                      "(the container only gets ttyUSB access if the driver is loaded at app start).",
                      flush=True)
                warned = "nodev"
            time.sleep(2); continue
        try:
            ser, baud = open_lidar(dev)
        except (serial.SerialException, OSError) as e:
            if warned != str(e):
                print(f"[lidar] open {dev} failed: {e}  "
                      "(Permission denied/Operation not permitted => restart the app after plugging "
                      "the LiDAR in so the container gets the ttyUSB device rule)", flush=True)
                warned = str(e)
            time.sleep(2); continue
        warned = None
        print(f"[lidar] opened {dev} @ {baud}", flush=True)
        total, t0 = 0, time.time()
        try:
            while True:
                d = ser.read(256)
                total += len(d)
                if time.time() - t0 >= 5:
                    print(f"[lidar] {total / 5:.0f} B/s from sensor"
                          f"{'  (NO DATA: check LiDAR power/motor/baud)' if total == 0 else ''}", flush=True)
                    total, t0 = 0, time.time()
                if not d: continue
                with lidar_lock:
                    c = lidar_client
                if c:
                    try: c.sendall(d)
                    except OSError:
                        with lidar_lock:
                            if lidar_client is c: lidar_client = None
        except (serial.SerialException, OSError) as e:
            print(f"[lidar] read error: {e}", flush=True)
        finally:
            ser.close()

def lidar_server():
    global lidar_client
    srv = socket.socket(); srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("0.0.0.0", LIDAR_PORT)); srv.listen(1)
    while True:
        conn, addr = srv.accept()
        conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        conn.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        conn.settimeout(2.0)
        print(f"[lidar] client {addr[0]} connected", flush=True)
        with lidar_lock: lidar_client = conn
        # Block until the PC goes away (recv returns b"" / errors), then drop it.
        try:
            while True:
                try:
                    if not conn.recv(1024): break
                except socket.timeout:
                    continue
        except OSError:
            pass
        with lidar_lock:
            if lidar_client is conn: lidar_client = None
        conn.close()
        print("[lidar] client disconnected", flush=True)

threading.Thread(target=tx_worker, daemon=True).start()
threading.Thread(target=cmd_worker, daemon=True).start()
threading.Thread(target=ctrl_server, daemon=True).start()
threading.Thread(target=lidar_reader, daemon=True).start()
threading.Thread(target=lidar_server, daemon=True).start()
threading.Thread(target=enc_monitor, daemon=True).start()
App.run()
