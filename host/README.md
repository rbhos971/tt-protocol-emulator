# Host driver

`protoemu.py` drives the chip's host SPI port. It runs on the demo board's RP2350 (MicroPython) and on a PC (CPython); the cocotb tests in `test/test_driver.py` run this exact file against the RTL.

- `ProtoEmu(transport)`: the host command set: `load`, `cfg`, `run` / `halt` / `restart`, the mask commands, `push` / `pop` / `try_pop`, `sram_read` / `sram_write`, `setup_lane`.
- Protocol helpers that load the matching firmware into a lane: `Uart`, `SpiController`, `I2CController`, `UsbLs` (60 or 48 MHz).
- Transports: `SoftSpi` (any pin objects with `value()`) and `demoboard_transport()`, which takes the ttboard SDK's pins for `ui_in[0..2]` / `uo_out[7]`. Any object with `xfer(list_of_bytes) -> list_of_bytes` works.

`fw_images.py` is generated from `firmware/*.pe` by `python3 tools/build_images.py`; rebuild it after changing firmware.

On the board: copy `protoemu.py` and `fw_images.py` to the RP2350, then run `examples/demo_board.py`.

Pin rules that come from the firmware: SPI MOSI = SCK + 1, I2C SCL = SDA + 1, USB D+ = D- + 1. UART TX can be any GPIO.
