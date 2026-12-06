"""Live, stationary occupancy map for the UNO Q YDLIDAR X2 stream."""
import argparse
from collections import deque
from functools import reduce
import math
import operator
import queue
import socket
import struct
import threading
import time


HEADER = b'\xaa\x55'
CELL_METRES = 0.05
RANGE_METRES = 8.0  # YDLIDAR X2 maximum range.
ORIGIN = round(RANGE_METRES / CELL_METRES)
SIDE = 2 * ORIGIN + 1
COLORS = (bytes((43, 51, 63)), bytes((226, 232, 240)), bytes((20, 113, 159)))


def packets(connection):
    """Recover packet boundaries across TCP reads and validate XOR checksums."""
    buffer = bytearray()
    while chunk := connection.recv(4096):
        buffer.extend(chunk)
        while len(buffer) >= 10:
            start = buffer.find(HEADER)
            if start < 0:
                del buffer[:-1]
                break
            del buffer[:start]
            if len(buffer) < 10:
                break
            kind, count, first, last, checksum = struct.unpack_from('<BBHHH', buffer, 2)
            if not count or not (first & last & 1) or first >= 46081 or last >= 46081:
                del buffer[0]
                continue
            length = 10 + 2 * count
            if len(buffer) < length:
                break
            samples = struct.unpack_from(f'<{count}H', buffer, 10)
            expected = reduce(operator.xor, samples, 0x55AA ^ first ^ last ^ (count << 8 | kind))
            if checksum != expected:
                del buffer[0]
                continue
            del buffer[:length]
            yield kind, first, last, samples


def scans(connection):
    """Collect complete revolutions between the sensor's scan-start packets."""
    points = None
    for kind, first, last, samples in packets(connection):
        if kind & 1:
            if points:
                yield points
            points = []
        if points is None:
            continue
        start = (first >> 1) / 64
        end = (last >> 1) / 64
        step = (end - start) % 360 / (len(samples) - 1) if len(samples) > 1 else 0
        for index, raw in enumerate(samples):
            distance_mm = (raw >> 2)
            distance = distance_mm / 1000
            if not 0.1 <= distance <= RANGE_METRES:
                continue
            correction = math.atan(21.8 * (155.3 - distance_mm) / (155.3 * distance_mm))
            angle = math.radians(start + index * step) + correction
            # Sensor angles increase clockwise. Mount orientation is uncalibrated.
            points.append((distance * math.sin(angle), -distance * math.cos(angle)))


def receive(host, port, updates, closed):
    while not closed.is_set():
        try:
            with socket.create_connection((host, port), timeout=2) as connection:
                connection.settimeout(2)
                for points in scans(connection):
                    if closed.is_set():
                        return
                    updates.put((time.monotonic(), points))
            updates.put((None, 'LiDAR disconnected. Reconnecting…'))
        except OSError as error:
            updates.put((None, f'LiDAR unavailable ({error}). Reconnecting…'))
        closed.wait(1)


def occupancy(revolutions):
    """Trace valid rays in a fixed sensor frame and mark their endpoints."""
    grid = bytearray(SIDE * SIDE)
    hits = set()
    for points in revolutions:
        for x, y in points:
            dx = round(x / CELL_METRES)
            dy = round(y / CELL_METRES)
            steps = max(abs(dx), abs(dy))
            for step in range(steps):
                column = ORIGIN + round(dx * step / steps)
                row = ORIGIN + round(dy * step / steps)
                grid[row * SIDE + column] = 1
            hits.add((ORIGIN + dy) * SIDE + ORIGIN + dx)
    for hit in hits:
        grid[hit] = 2
    return b''.join(COLORS[cell] for cell in grid)


class LidarView:
    def __init__(self, tk, root, host, port):
        self.tk = tk
        self.root = root
        self.updates = queue.SimpleQueue()
        self.closed = threading.Event()
        self.revolutions = deque(maxlen=3)
        self.last_scan = None
        self.status = tk.StringVar(value=f'Connecting to {host}:{port}…')
        root.title('UNO Q | Live LiDAR Map')
        root.configure(background='#141c28', padx=20, pady=16)
        tk.Label(root, text='Live LiDAR Map', font=('Sans', 20, 'bold'),
                 fg='#f1f5f9', bg='#141c28').pack(anchor='w')
        tk.Label(root, textvariable=self.status, fg='#e2e8f0',
                 bg='#141c28').pack(anchor='w', pady=(4, 12))
        size = SIDE * 2
        self.canvas = tk.Canvas(root, width=size, height=size, bg='#2b333f',
                                highlightthickness=0)
        self.canvas.pack()
        self.image_item = self.canvas.create_image(0, 0, anchor='nw')
        self.draw_grid(size)
        tk.Label(root, text='Light: observed free     Blue: LiDAR return     Dark: unknown',
                 fg='#e2e8f0', bg='#141c28').pack(anchor='w', pady=(10, 0))
        root.protocol('WM_DELETE_WINDOW', self.close)
        threading.Thread(target=receive, args=(host, port, self.updates, self.closed),
                         daemon=True).start()
        root.after(100, self.update)

    def draw_grid(self, size):
        center = size // 2
        for metres in (2, 4, 6, 8):
            r = round(2 * metres / CELL_METRES)
            self.canvas.create_oval(center-r, center-r, center+r, center+r,
                                    outline='#8291a5', dash=(2, 6))
            self.canvas.create_text(center+8, center-r+9, text=f'{metres} m',
                                    anchor='w', fill='#8a9caf')
        self.canvas.create_oval(center-5, center-5, center+5, center+5,
                                fill='#ffbf69', outline='#141c28', width=2)

    def update(self):
        changed = False
        while not self.updates.empty():
            stamp, payload = self.updates.get()
            if stamp is None:
                self.revolutions.clear()
                self.last_scan = None
                self.status.set(payload)
            else:
                self.revolutions.append(payload)
                self.last_scan = stamp
                changed = True
        if changed and self.revolutions:
            pixels = occupancy(self.revolutions)
            ppm = f'P6\n{SIDE} {SIDE}\n255\n'.encode() + pixels
            self.image = self.tk.PhotoImage(data=ppm, format='PPM').zoom(2, 2)
            self.canvas.itemconfigure(self.image_item, image=self.image)
            self.status.set(f'Live  •  {len(self.revolutions[-1])} returns in latest scan'
                            '  •  LiDAR at center')
        elif self.last_scan is not None and time.monotonic() - self.last_scan > 1:
            self.status.set('Waiting for a fresh scan. Showing the last map.')
        self.root.after(100, self.update)

    def close(self):
        self.closed.set()
        self.root.destroy()


def main():
    import tkinter as tk

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--host', default='192.168.29.249')
    parser.add_argument('--port', type=int, default=8888)
    args = parser.parse_args()
    root = tk.Tk()
    LidarView(tk, root, args.host, args.port)
    root.mainloop()


if __name__ == '__main__':
    main()
