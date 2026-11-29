#include <Arduino.h>
#include <stdio.h>
#include <string.h>
#include "config.h"
#include "motor.h"
#include "can_comm.h"
#include "manual.h"
#include "pc.h"
#include "auto.h"
#include "motor_telemetry.h"
#include "latency.h"

enum ControlMode {
    IDLE,
    PC,
    MANUAL,
    AUTO
};

ControlMode mode = IDLE;

bool armed = false;
bool stop_pending = true;

unsigned long last_rx = 0;
unsigned long last_stop_try = 0;

int prev_x = 0;
int prev_y = 0;

// Stop Request
void request_stop() {
    armed = false;
    stop_pending = true;
    last_stop_try = millis() - STOP_RETRY_INTERVAL_MS;
}

// Stop Control
void service_stop() {
    if (stop_pending && millis() - last_stop_try >= STOP_RETRY_INTERVAL_MS) {
        last_stop_try = millis();
        stop_pending = !motor_stop_all();
    }
}

// Control Mode Change
void set_mode(ControlMode new_mode) {
    if (mode == new_mode) return;

    request_stop();
    mode = new_mode;

    switch (mode) {
        case PC:
            Serial.println("Mode: PC");
            break;

        case MANUAL:
            Serial.println("Mode: MANUAL");
            break;

        case AUTO:
            Serial.println("Mode: AUTO");
            break;

        case IDLE:
            Serial.println("Mode: IDLE");
            break;
    }
}

// Control Command
void handle_command(ControlMode new_mode, int x, int y, int flag = 1) {
    last_rx = millis();

    set_mode(new_mode);

    if (stop_pending) { latency_status(2); return; }
    if (mode == IDLE) { latency_status(3); return; }

    // AUTO는 전달받은 오차값으로 바로 추적
    if (mode == AUTO) {
        if (!auto_control(int16_t(x), int16_t(y), flag)) {
            latency_status(6);
            request_stop();
        } else {
            armed = true;
            latency_status(1);
        }
        return;
    }

    latency_status(4);
    // Neutral Position Check
    if (!armed) {
        bool neutral = (mode == PC && x == 'x') ||
                       (mode == MANUAL && x == 0 && y == 0);

        if (neutral) {
            armed = true;
            prev_x = x;
            prev_y = y;
        }

        return;
    }

    // Skip Identical Commands
    if (x == prev_x && y == prev_y) { latency_status(5); return; }

    bool success = false;

    switch (mode) {
        case PC:
            success = pc_control((char)x);
            break;

        case MANUAL:
            success = manual_control(x, y);
            break;

        default:
            return;
    }

    latency_status(success ? 1 : 6);
    if (success) {
        prev_x = x;
        prev_y = y;
    } else {
        request_stop();
    }
}

// Forward pixel errors supplied by the vision integration.
void handle_vision_error(int16_t dx, int16_t dy, int flag) {
    handle_command(AUTO, dx, dy, flag);
}

// Serial Data Parsing
void process_command(char* data) {
    if (strcmp(data, "L,1") == 0 || strcmp(data, "L,0") == 0) {
        latency_enable(data[2] == '1');
        return;
    }
    // Explicit stop must bypass arming and duplicate-command suppression.
    if (strcmp(data, "STOP") == 0) {
        last_rx = millis();
        request_stop();
        service_stop();
        Serial.println(stop_pending ? "ACK,STOP,CAN_TX_FAILED" : "ACK,STOP,CAN_TX_OK");
        return;
    }
    if (strcmp(data, "T,1") == 0 || strcmp(data, "T,0") == 0) {
        telemetry_enable(data[2] == '1');
        return;
    }
    if (strncmp(data, "P,", 2) == 0 &&
        strlen(data) == 3) {

        char key = data[2];

        if (strchr("wasdx", key)) {
            handle_command(PC, key, 0);
        }
    }

    else if (strncmp(data, "M,", 2) == 0) {
        long x, y;
        char extra;

        if (sscanf(data + 2, "%ld,%ld%c",
                   &x, &y, &extra) == 2) {

            if (x < -JOYSTICK_MAX || x > JOYSTICK_MAX ||
                y < -JOYSTICK_MAX || y > JOYSTICK_MAX) {
                return;
            }

            if (abs(x) <= JOYSTICK_DEADZONE) x = 0;
            if (abs(y) <= JOYSTICK_DEADZONE) y = 0;

            handle_command(MANUAL, x, y);
        }
    }
    
    else if (strncmp(data, "A,", 2) == 0) {
        long dx, dy, flag;
        char extra;

        if (sscanf(data + 2, "%ld,%ld,%ld%c",
                &dx, &dy, &flag, &extra) == 3) {

            if (dx < -32768L || dx > 32767L ||
                dy < -32768L || dy > 32767L) {
                return;
            }

            if (flag != 0 && flag != 1) {
                return;
            }

            handle_command(AUTO, int16_t(dx), int16_t(dy), int(flag));
        }
    }

    else if (strcmp(data, "I") == 0) {
        handle_command(IDLE, 0, 0);
    }

}

// Serial Reception
void serial_receive() {
    static char buffer[COMMAND_BUFFER_SIZE];
    static uint8_t index = 0;
    static bool overflow = false;

    while (Serial.available() > 0) {
        char c = Serial.read();

        if (c == '\n') {
            buffer[index] = '\0';

            if (!overflow) {
                const uint32_t received = micros();
                char* command = buffer;
                bool traced = false;
                if (latency_enabled() && strncmp(buffer, "L,", 2) == 0) {
                    char* end;
                    unsigned long seq = strtoul(buffer + 2, &end, 10);
                    if (end != buffer + 2 && *end == ',' && seq > 0 && seq <= 65535UL) {
                        command = end + 1;
                        latency_begin((uint16_t)seq, received);
                        traced = true;
                    }
                }
                process_command(command);
                if (traced) latency_end();
            }

            index = 0;
            overflow = false;
        }

        else if (c != '\r' && !overflow) {
            if (index < sizeof(buffer) - 1) {
                buffer[index++] = c;
            } else {
                overflow = true;
            }
        }
    }
}

void setup() {

    Serial.begin(SERIAL_BAUD_RATE);

    if (!can_init()) {
        Serial.println("CAN Init Failed");

        while (1) {
            delay(1000);
        }
    }

    Serial.println("CAN Init Success");

    delay(STARTUP_DELAY_MS);

    request_stop();
}

void loop() {
    // Communication Timeout
    if (mode != IDLE && millis() - last_rx >= CONTROL_TIMEOUT_MS) {
        set_mode(IDLE);
    }
    

    service_stop();

    serial_receive();

    telemetry_update();

    latency_service();

    service_stop();
}
