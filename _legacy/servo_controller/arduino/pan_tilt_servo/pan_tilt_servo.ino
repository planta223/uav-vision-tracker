#include <stdlib.h>
#include <string.h>

// Arduino Uno R3. Motor 1 = Tilt; Motor 2 = Pan.
const byte MOTOR1_EN = 2;
const byte MOTOR1_STP = 3;
const byte MOTOR1_DIR = 4;
const byte MOTOR2_EN = 5;
const byte MOTOR2_STP = 6;
const byte MOTOR2_DIR = 7;
const byte STATUS_LED_PIN = LED_BUILTIN;

const int MAX_STEP_RATE = 1200;
const unsigned long STEP_HIGH_US = 100;
const unsigned long STEP_LOW_MIN_US = 100;
const unsigned long CONTROL_TIMEOUT_MS = 500;

struct StepperAxis {
  byte enablePin;
  byte stepPin;
  byte dirPin;
  int speedStepsPerSec;
  bool pulseHigh;
  byte lastDirLevel;
  unsigned long nextStepAtUs;
  unsigned long pulseOffAtUs;
  unsigned long dirReadyAtUs;
};

// Positive speed uses DIR=LOW, matching the supplied CW test.
StepperAxis tiltAxis = {MOTOR1_EN, MOTOR1_STP, MOTOR1_DIR, 0, false, LOW, 0, 0, 0};
StepperAxis panAxis  = {MOTOR2_EN, MOTOR2_STP, MOTOR2_DIR, 0, false, LOW, 0, 0, 0};

char lineBuffer[40];
byte lineLength = 0;
unsigned long lastControlMs = 0;
int lastPanSpeed = 0;
int lastTiltSpeed = 0;
unsigned long ledOffAtMs = 0;

void initializeAxis(StepperAxis &axis) {
  pinMode(axis.enablePin, OUTPUT);
  pinMode(axis.stepPin, OUTPUT);
  pinMode(axis.dirPin, OUTPUT);
  digitalWrite(axis.stepPin, LOW);
  digitalWrite(axis.dirPin, LOW);
  digitalWrite(axis.enablePin, LOW);  // EN active LOW per supplied driver test
  axis.speedStepsPerSec = 0;
  axis.pulseHigh = false;
  axis.lastDirLevel = LOW;
  axis.nextStepAtUs = micros() + 10;
  axis.pulseOffAtUs = 0;
  axis.dirReadyAtUs = axis.nextStepAtUs;
}

void updateAxis(StepperAxis &axis) {
  unsigned long now = micros();
  if (axis.pulseHigh) {
    if ((long)(now - axis.pulseOffAtUs) >= 0) {
      digitalWrite(axis.stepPin, LOW);
      axis.pulseHigh = false;
    }
    return;
  }
  if (axis.speedStepsPerSec == 0) return;

  bool positive = axis.speedStepsPerSec > 0;
  byte wantedDir = positive ? LOW : HIGH;
  if (axis.lastDirLevel != wantedDir) {
    digitalWrite(axis.dirPin, wantedDir);
    axis.lastDirLevel = wantedDir;
    axis.dirReadyAtUs = now + 10;
    return;
  }

  unsigned long intervalUs = 1000000UL / abs(axis.speedStepsPerSec);
  const unsigned long minInterval = STEP_HIGH_US + STEP_LOW_MIN_US;
  if (intervalUs < minInterval) intervalUs = minInterval;
  if ((long)(now - axis.nextStepAtUs) >= 0 && (long)(now - axis.dirReadyAtUs) >= 0) {
    digitalWrite(axis.stepPin, HIGH);
    axis.pulseHigh = true;
    axis.pulseOffAtUs = now + STEP_HIGH_US;
    axis.nextStepAtUs = now + intervalUs;
  }
}

void processLine(char *line) {
  if (line[0] == '\0') return;

  // Protocol: V,<pan steps/s>,<tilt steps/s>; centered stick sends zero speed.
  if (line[0] != 'V' || line[1] != ',') return;
  char *comma = strchr(line + 2, ',');
  if (comma == nullptr) return;
  *comma = '\0';
  char *endPan;
  char *endTilt;
  long pan = strtol(line + 2, &endPan, 10);
  long tilt = strtol(comma + 1, &endTilt, 10);
  if (*endPan != '\0' || *endTilt != '\0') return;

  pan = constrain(pan, -MAX_STEP_RATE, MAX_STEP_RATE);
  tilt = constrain(tilt, -MAX_STEP_RATE, MAX_STEP_RATE);
  if (pan != lastPanSpeed || tilt != lastTiltSpeed) {
    digitalWrite(STATUS_LED_PIN, HIGH);
    ledOffAtMs = millis() + 150;
  }
  lastPanSpeed = (int)pan;
  lastTiltSpeed = (int)tilt;
  panAxis.speedStepsPerSec = lastPanSpeed;
  tiltAxis.speedStepsPerSec = lastTiltSpeed;
  lastControlMs = millis();

  Serial.print("ACK,V,");
  Serial.print(lastPanSpeed);
  Serial.print(',');
  Serial.println(lastTiltSpeed);
}

void setup() {
  Serial.begin(115200);
  pinMode(STATUS_LED_PIN, OUTPUT);
  digitalWrite(STATUS_LED_PIN, LOW);
  initializeAxis(tiltAxis);
  initializeAxis(panAxis);
  lastControlMs = millis();
}

void loop() {
  while (Serial.available() > 0) {
    char c = (char)Serial.read();
    if (c == '\n') {
      lineBuffer[lineLength] = '\0';
      processLine(lineBuffer);
      lineLength = 0;
    } else if (c != '\r') {
      if (lineLength < sizeof(lineBuffer) - 1) lineBuffer[lineLength++] = c;
      else lineLength = 0;
    }
  }

  // Stop both stepper axes on standby, controller disconnect, or serial timeout.
  if (millis() - lastControlMs > CONTROL_TIMEOUT_MS) {
    panAxis.speedStepsPerSec = 0;
    tiltAxis.speedStepsPerSec = 0;
  }
  updateAxis(tiltAxis);
  updateAxis(panAxis);


  if (digitalRead(STATUS_LED_PIN) == HIGH && (long)(millis() - ledOffAtMs) >= 0) {
    digitalWrite(STATUS_LED_PIN, LOW);
  }
}
