import serial
import pygame
import time
from software.test.program_entry.vision_input import VisionInput
import argparse
from pathlib import Path
from software.test.logger.latency_logger import LatencyLogger

parser = argparse.ArgumentParser()
parser.add_argument('--port', default='COM7')
parser.add_argument('--latency-csv', type=Path)
parser.add_argument('--scenario', default='auto')
parser.add_argument('--notes', default='', help='Load, supply voltage, environment and other trial conditions')
args = parser.parse_args()

pygame.init()
pygame.joystick.init()

# Xbox Connection
joystick = None

if pygame.joystick.get_count() > 0:
    joystick = pygame.joystick.Joystick(0)
    joystick.init()
    print("Connected:", joystick.get_name())

# Serial Communication
ser = serial.Serial(args.port, 115200, timeout=0, write_timeout=0.2)
time.sleep(3)

screen = pygame.display.set_mode((500, 250))
clock = pygame.time.Clock()
font = pygame.font.SysFont("Arial", 24)

mode = "PC"
running = True
latency = None
if args.latency_csv:
    latency = LatencyLogger(args.latency_csv, ser, dict(port=args.port, baud=115200, control_hz=20,
                            scenario=args.scenario, notes=args.notes, vision_dir=str(Path(__file__).resolve().parents[3] / 'software' / 'vision')))
    ser.write(b'L,1\nT,1\n')
vision = VisionInput(latency=latency)
previous_mode = mode


# Vision Data
def get_vision_data():
    return vision.read()


try:
    while running:

        # Event Processing
        for event in pygame.event.get():

            if event.type == pygame.QUIT:
                running = False

            elif event.type == pygame.KEYDOWN:

                if event.key == pygame.K_F1:
                    mode = "PC"

                elif event.key == pygame.K_F2:
                    mode = "MANUAL"

                elif event.key == pygame.K_F3:
                    try:
                        vision.start()
                    except OSError as exc:
                        print("Vision start failed:", exc, flush=True)
                    else:
                        mode = "AUTO"

                elif event.key == pygame.K_ESCAPE:
                    running = False

            elif event.type == pygame.JOYDEVICEADDED:
                if joystick is None:
                    joystick = pygame.joystick.Joystick(
                        event.device_index
                    )
                    joystick.init()

            elif event.type == pygame.JOYDEVICEREMOVED:
                joystick = None

        if not running:
            break

        # Default: IDLE
        data = "I"
        vision_meta = None
        scenario = mode.lower()

        if mode == "AUTO" or pygame.key.get_focused():

            # PC Mode
            if mode == "PC":

                keys = pygame.key.get_pressed()
                cmd = "x"

                if keys[pygame.K_a]:
                    cmd = "a"
                elif keys[pygame.K_d]:
                    cmd = "d"
                elif keys[pygame.K_w]:
                    cmd = "w"
                elif keys[pygame.K_s]:
                    cmd = "s"

                data = f"P,{cmd}"

            # Manual Mode
            elif mode == "MANUAL":

                if joystick is not None:
                    x = round(joystick.get_axis(0) * 1200)
                    y = round(joystick.get_axis(1) * 1200)

                    data = f"M,{x},{y}"

            # Auto Mode
            elif mode == "AUTO":
                sample = vision.read(with_metadata=True) if latency else None
                result = sample[0] if sample else (None if latency else get_vision_data())
                if sample:
                    vision_meta = sample[1]
                    vision_meta['selected_ns'] = time.perf_counter_ns()
                if result is not None:
                    deltaX, deltaY, flag = result
                    data = f"A,{deltaX},{deltaY},{flag}"
                    scenario = "normal_tracking" if flag else "target_lost"
                else:
                    scenario = "vision_stale"

        # Serial Transmission
        if mode != previous_mode:
            scenario = 'mode_transition'
        previous_mode = mode
        if latency:
            latency.send(data, args.scenario if args.scenario != 'auto' else scenario, vision_meta)
        else:
            ser.write(f"{data}\n".encode())


        # Show Arduino mode changes and CAN results without blocking pygame.
        if not latency and ser.in_waiting:
            response = ser.read(ser.in_waiting)
            print(response.decode("utf-8", errors="replace"), end="", flush=True)

        # Display
        screen.fill((25, 25, 25))

        lines = [
            f"Mode: {mode}",
            f"Command: {data}",
            "F1: PC   F2: MANUAL   F3: AUTO",
            "ESC: Exit",
            f"Xbox: {'Connected' if joystick else 'Disconnected'}"
        ]

        for i, line in enumerate(lines):
            text = font.render(line, True, (255, 255, 255))
            screen.blit(text, (20, 20 + i * 42))

        pygame.display.set_caption("Pan & Tilt Control")
        pygame.display.flip()

        # 20 Hz
        clock.tick(20)

finally:
    try:
        ser.write(b"I\n")
        ser.flush()
    finally:
        try:
            vision.close()
            if latency:
                time.sleep(0.2)  # drain final command/cancellation records with RX thread active
                try:
                    ser.write(b'T,0\nL,0\n')
                finally:
                    latency.close()
        finally:
            ser.close()
            pygame.quit()
