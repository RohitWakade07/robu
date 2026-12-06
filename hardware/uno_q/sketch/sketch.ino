// Arduino UNO Q — MCU side (STM32U585, Zephyr core)
// Real-time: motors + encoders + PI speed loop, actuator, MPU6050.
// ROS2 / Wi-Fi / LiDAR TCP live on the Linux side (python/main.py) via Bridge.

#include <Arduino.h>
#include <Wire.h>
#include <Arduino_RouterBridge.h>
#include <zephyr/kernel.h>

// Declared up here so the IDE's auto-generated function prototypes can see it.
struct ImuSample { float ax, ay, az, gz; };

// ---------------- PINS (UNO Q headers) ----------------
// Wiring confirmed by the robot owner. No NeoPixel: A2 is the left motor IN3.
// Right motor
#define ENA_R   3    // PWM
#define IN1_R   10
#define IN2_R   11
#define ENC_R_A 2
#define ENC_R_B 4
// Left motor
#define ENB_L   5    // PWM
#define IN3_L   A2
#define IN4_L   A4
#define ENC_L_A 7
#define ENC_L_B 8
// Linear actuator
#define ENA_ACT 6    // PWM
#define IN1_ACT A0
#define IN2_ACT A1
// LiDAR motor PWM (LiDAR data -> USB on Linux side)
#define LIDAR_MOTOR_PIN 9
// MPU6050 on SDA/SCL
const int MPU_ADDR = 0x68;


// ---------------- CONSTANTS ----------------
const float WHEEL_RADIUS = 0.1, WHEEL_SEPARATION = 0.42, TICKS_PER_REV = 5040.0;
const float SPEED_MM_PER_SEC = 5.25, MAX_STROKE_MM = 200.0;
const int   ACT_PWM_SPEED = 255;
float accel_bias[3] = {-1.31458, -0.46711, -0.15904};
float gyro_bias[3]  = {-0.03091,  0.06526,  0.01792};

// ---------------- STATE ----------------
volatile long leftTicks = 0, rightTicks = 0;
volatile float target_l = 0, target_r = 0;          // ticks/s
long last_l = 0, last_r = 0;
unsigned long last_ctrl = 0, last_imu = 0, last_cmd = 0;

float cur_pos_mm = 0, tgt_pos_mm = 0;
bool act_moving = false;
int act_dir = 0;                                    // +1 extending, -1 retracting
float pwm_l = 0, pwm_r = 0;                         // last wheel PWM (debug)
unsigned long last_dbg = 0;
unsigned long last_enc_dbg = 0;
unsigned long act_start = 0, act_dur = 0;

// ---------------- ENCODER ISRs ----------------
void isr_L_A() { if (digitalRead(ENC_L_A) == digitalRead(ENC_L_B)) leftTicks++;  else leftTicks--; }
void isr_L_B() { if (digitalRead(ENC_L_A) != digitalRead(ENC_L_B)) leftTicks++;  else leftTicks--; }
void isr_R_A() { if (digitalRead(ENC_R_A) == digitalRead(ENC_R_B)) rightTicks--; else rightTicks++; }
void isr_R_B() { if (digitalRead(ENC_R_A) != digitalRead(ENC_R_B)) rightTicks--; else rightTicks++; }

void driveMotor(int en, int in1, int in2, float u) {
  int s = min(255, abs((int)u));
  if (s > 0 && s < 70) s = 70;
  if (u == 0)      { digitalWrite(in1, LOW);  digitalWrite(in2, LOW);  analogWrite(en, 0); }
  else if (u > 0)  { digitalWrite(in1, HIGH); digitalWrite(in2, LOW);  analogWrite(en, s); }
  else             { digitalWrite(in1, LOW);  digitalWrite(in2, HIGH); analogWrite(en, s); }
}

// ---------------- BRIDGE RPCs (called from Linux) ----------------

// Open-loop drive: cmd_vel -> wheel PWM directly. No encoder or IMU data is used, so a dead
// encoder, a slow telemetry path or a stalled Bridge notify can't affect how the robot drives.
const float MAX_WHEEL_SPEED_MPS = 0.5;   // wheel speed at PWM 255 -- tune to your robot
float pwm_from_speed(float v) { return constrain(v / MAX_WHEEL_SPEED_MPS * 255.0, -255.0, 255.0); }

void apply_drive() {
  driveMotor(ENB_L, IN3_L, IN4_L, pwm_l);
  driveMotor(ENA_R, IN1_R, IN2_R, pwm_r);
}

void set_twist(float lin_x, float ang_z) {
  // Positive network/ROS linear X is forward on this chassis.
  const float motor_linear = -lin_x;
  float vl = motor_linear - ang_z * WHEEL_SEPARATION / 2.0;
  float vr = motor_linear + ang_z * WHEEL_SEPARATION / 2.0;
  pwm_l = pwm_from_speed(vl);
  pwm_r = pwm_from_speed(vr);
  last_cmd = millis();
  apply_drive();                      // act immediately, not on the next loop pass
}

void set_position(float mm) {
  float new_tgt = constrain(mm, 0.0, MAX_STROKE_MM);
  if (act_moving) {
    // Re-target mid-move: stop, credit the travel done so far, then plan from there.
    if (fabs(new_tgt - tgt_pos_mm) < 0.5) return;     // PC repeating the same target
    float done = act_dir * ((millis() - act_start) / 1000.0) * SPEED_MM_PER_SEC;
    cur_pos_mm = constrain(cur_pos_mm + done, 0.0, MAX_STROKE_MM);
    digitalWrite(IN1_ACT, LOW); digitalWrite(IN2_ACT, LOW); analogWrite(ENA_ACT, 0);
    act_moving = false;
  }
  tgt_pos_mm = new_tgt;
  float d = tgt_pos_mm - cur_pos_mm;
  if (fabs(d) > 0.5) {
    act_dir = d > 0 ? 1 : -1;
    act_dur = (unsigned long)((fabs(d) / SPEED_MM_PER_SEC) * 1000.0);
    digitalWrite(IN1_ACT, d > 0 ? HIGH : LOW);
    digitalWrite(IN2_ACT, d > 0 ? LOW : HIGH);
    analogWrite(ENA_ACT, ACT_PWM_SPEED);
    act_start = millis();
    act_moving = true;
  }
  Serial.print("[act] target "); Serial.print(tgt_pos_mm);
  Serial.print(" mm, from "); Serial.print(cur_pos_mm);
  Serial.print(" mm, run "); Serial.print(act_moving ? act_dur : 0); Serial.println(" ms");
}

// ---------------- IMU (own thread) ----------------
// All I2C traffic happens here. A stuck bus (bad SDA/SCL wiring, dead MPU6050) can only
// stall this thread: the Bridge, motors, safety stop and encoder telemetry keep running.
// Only loop() talks to the Bridge; this thread just leaves the latest sample behind.
ImuSample imu_sample;
volatile unsigned long imu_seq = 0;                 // bumps on every good read
long imu_fail = 0;                                  // 50 ms periods without a new sample

K_THREAD_STACK_DEFINE(imu_stack, 2048);
struct k_thread imu_thread;

bool mpu_read(ImuSample &out) {
  Wire.beginTransmission(MPU_ADDR); Wire.write(0x3B);
  if (Wire.endTransmission(false) != 0) return false;
  if (Wire.requestFrom((uint8_t)MPU_ADDR, (uint8_t)14) != 14) return false;
  int16_t v[7];
  for (int i = 0; i < 7; i++) { int hi = Wire.read(); int lo = Wire.read(); v[i] = (hi << 8) | lo; }
  out.ax = (v[0]/16384.0)*9.81 - accel_bias[0];
  out.ay = (v[1]/16384.0)*9.81 - accel_bias[1];
  out.az = (v[2]/16384.0)*9.81 - accel_bias[2];
  out.gz = (v[6]/65.5)*(PI/180.0) - gyro_bias[2];
  return true;
}

void mpu_wake() {
  Wire.beginTransmission(MPU_ADDR); Wire.write(0x6B); Wire.write(0x00); Wire.endTransmission(true);
}

void imu_task(void *, void *, void *) {
  k_msleep(2000);                                   // let the Bridge come up first
  Wire.begin();
  mpu_wake();
  int misses = 0;
  while (true) {
    ImuSample s;
    if (mpu_read(s)) {
      noInterrupts(); imu_sample = s; imu_seq++; interrupts();
      misses = 0;
    } else if (++misses >= 20) {                    // ~1 s silent: try waking it again
      mpu_wake();
      misses = 0;
    }
    k_msleep(50);                                   // 20 Hz
  }
}

void send_imu() {
  static unsigned long sent_seq = 0, last_err = 0;
  noInterrupts(); ImuSample s = imu_sample; unsigned long seq = imu_seq; interrupts();
  if (seq != sent_seq) {
    sent_seq = seq;
    imu_fail = 0;
    Bridge.notify("imu", s.ax, s.ay, s.az, s.gz);
  } else if (++imu_fail >= 20 && millis() - last_err >= 1000) {
    last_err = millis();
    Bridge.notify("imu_err", (double)imu_fail);
  }
}

// ---------------- SETUP ----------------
void setup() {
  pinMode(ENA_R, OUTPUT); pinMode(IN1_R, OUTPUT); pinMode(IN2_R, OUTPUT);
  pinMode(ENB_L, OUTPUT); pinMode(IN3_L, OUTPUT); pinMode(IN4_L, OUTPUT);
  pinMode(ENA_ACT, OUTPUT); pinMode(IN1_ACT, OUTPUT); pinMode(IN2_ACT, OUTPUT);
  apply_drive();                                    // wheels stopped

  Bridge.begin();                                   // first: nothing slow before the link is up
  Bridge.provide("set_twist", set_twist);
  Bridge.provide("set_position", set_position);

  Serial.begin(115200);
  pinMode(LIDAR_MOTOR_PIN, OUTPUT); analogWrite(LIDAR_MOTOR_PIN, 150);

  pinMode(ENC_L_A, INPUT_PULLUP); pinMode(ENC_L_B, INPUT_PULLUP);
  pinMode(ENC_R_A, INPUT_PULLUP); pinMode(ENC_R_B, INPUT_PULLUP);
  attachInterrupt(digitalPinToInterrupt(ENC_L_A), isr_L_A, CHANGE);
  attachInterrupt(digitalPinToInterrupt(ENC_L_B), isr_L_B, CHANGE);
  attachInterrupt(digitalPinToInterrupt(ENC_R_A), isr_R_A, CHANGE);
  attachInterrupt(digitalPinToInterrupt(ENC_R_B), isr_R_B, CHANGE);

  // Lower priority than loop(), so it can never hold up driving.
  k_thread_create(&imu_thread, imu_stack, K_THREAD_STACK_SIZEOF(imu_stack), imu_task,
                  NULL, NULL, NULL, K_PRIO_PREEMPT(10), 0, K_NO_WAIT);
}

// ---------------- LOOP ----------------
void loop() {
  unsigned long now = millis();

  // Safety: stop if no cmd_vel for 500 ms (Linux side / Wi-Fi dropped)
  // Runs first every pass, before any sensor/telemetry work.
  if (now - last_cmd > 500 && (pwm_l != 0 || pwm_r != 0)) {
    pwm_l = 0; pwm_r = 0;
    apply_drive();
  }

  // Driving above is fully independent of everything below: IMU and encoders are
  // telemetry only (MCU -> PC) and never feed back into the motor commands.

  // 20 Hz IMU (50 Hz notify flooded the Bridge and starved set_twist RPCs)
  if (now - last_imu >= 50) { last_imu = now; send_imu(); }

  // 10 Hz encoder telemetry
  if (now - last_ctrl >= 100) {
    last_ctrl = now;
    noInterrupts(); long cl = leftTicks, cr = rightTicks; interrupts();
    Bridge.notify("ticks", (double)cl, (double)cr);

    if (now - last_enc_dbg >= 1000) {   // 1 Hz encoder print to Serial Monitor
      last_enc_dbg = now;
      Serial.print("[enc] ticks L/R "); Serial.print(cl); Serial.print('/'); Serial.println(cr);
    }
    if ((pwm_l != 0 || pwm_r != 0) && now - last_dbg >= 500) {   // only while driving, 2 Hz
      last_dbg = now;
      Serial.print("[drv] pwm L/R "); Serial.print(pwm_l); Serial.print('/'); Serial.println(pwm_r);
    }
  }

  if (act_moving && (now - act_start >= act_dur)) {
    digitalWrite(IN1_ACT, LOW); digitalWrite(IN2_ACT, LOW); analogWrite(ENA_ACT, 0);
    cur_pos_mm = tgt_pos_mm;
    act_moving = false;
  }

  delay(2);                           // yield so the lower-priority IMU thread gets CPU time
}