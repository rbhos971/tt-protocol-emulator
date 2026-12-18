# Demo for the Tiny Tapeout demo board (MicroPython on the RP2350).
# Copy host/protoemu.py and host/fw_images.py to the board, then run this file.
# Not yet run on silicon: chips from the March 2027 shuttle are needed for that.
from ttboard.demoboard import DemoBoard
import protoemu as pe
from fw_images import IMAGES

tt = DemoBoard.get()
tt.shuttle.tt_um_rbhos971_protoemu.enable()
tt.clock_project_PWM(60000000)
tt.ui_in[0] = 1
tt.reset_project(True)
tt.reset_project(False)

emu = pe.ProtoEmu(pe.demoboard_transport(tt))

uart = pe.Uart(emu, IMAGES, lane=0, tx=0, baud=115200)
uart.write(b"Hello from the protocol emulator\r\n")

i2c = pe.I2CController(emu, IMAGES, lane=2, sda=4, clkdiv=60)
found = [a for a in range(0x08, 0x78) if i2c.probe(a)]
print("I2C devices on GPIO4/5:", [hex(a) for a in found])

for lane in range(pe.NUM_LANES):
    print("lane", lane, "status", hex(emu.status(lane)))
