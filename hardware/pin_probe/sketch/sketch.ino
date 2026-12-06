// Listen-only wiring probe. Drives NOTHING: every probed pin is an input.
// Turn one wheel at a time by hand and see which pins pulse.
#include <Arduino.h>
#include <Arduino_RouterBridge.h>

// All pins that either wiring layout uses for encoders: D2 D3 D4 D5 D7 D8
volatile long n2 = 0, n3 = 0, n4 = 0, n5 = 0, n7 = 0, n8 = 0;
void i2() { n2++; }
void i3() { n3++; }
void i4() { n4++; }
void i5() { n5++; }
void i7() { n7++; }
void i8() { n8++; }

void setup() {
  Bridge.begin();
  const int pins[] = {2, 3, 4, 5, 7, 8};
  void (*isr[])() = {i2, i3, i4, i5, i7, i8};
  for (int i = 0; i < 6; i++) {
    pinMode(pins[i], INPUT_PULLUP);
    attachInterrupt(digitalPinToInterrupt(pins[i]), isr[i], CHANGE);
  }
}

void loop() {
  noInterrupts();
  long a = n2, b = n3, c = n4, d = n5, e = n7, f = n8;
  interrupts();
  Bridge.notify("probe", (double)a, (double)b, (double)c, (double)d, (double)e, (double)f);
  delay(1000);
}
