from arduino.app_utils import App, Bridge

PINS = (2, 3, 4, 5, 7, 8)
last = [0] * 6


def on_probe(*counts):
    global last
    delta = [int(now - before) for now, before in zip(counts, last)]
    last = list(counts)
    print("[probe] " + "  ".join(f"D{p}={int(c)}(+{d})" for p, c, d in zip(PINS, counts, delta)),
          flush=True)


Bridge.provide("probe", on_probe)
App.run()
