## How it works

A programmable protocol emulator. Instead of fixed UART/SPI/I2C blocks, the chip has four programmable "lanes" that run firmware to bit-bang protocols on 8 shared GPIO pins. The lanes run independently, so for example UART, SPI and I2C can all run at once.

- **Lane core (x4):** runs programs of up to 256 16-bit instructions straight from an IHP SRAM macro. Instructions: `jmp`, `wait`, `in`, `out`, `push`/`pull`, `mov`, `set`, `irq`, with per-instruction delay and side-set, a clock divider, a shift-in and a shift-out register with autopush/autopull, and 8-deep TX/RX FIFOs.
- **Host port:** an SPI target on `ui[0..2]`/`uo[7]` lets a host (the RP2350 on the demo board) load programs, write config registers, start/stop the core, and exchange data through the FIFOs. A fast 4-bit parallel port on `ui[7:3]`/`uo[4:0]` streams FIFO data at over 10x the SPI rate for fast protocols such as 10BASE-T.
- **CRC unit:** a CRC register with a programmable polynomial (up to 32 bits on lanes 0 and 1, 16 bits on lanes 2 and 3) that updates as bits shift through `in` or `out`, so firmware can generate or check CAN, USB, Ethernet and other CRCs at wire speed. It can append the CRC to the outgoing data by itself when the TX FIFO runs dry.
- **Line coder:** NRZI, USB and CAN bit stuffing/destuffing, Manchester encode/decode with clock recovery, NRZ clock recovery on every lane (resync on every edge, programmable sample point) with hardware destuffing, USB SE0 detection and a CAN bus monitor, and differential output on the pin path, so the same lane can speak line-coded protocols.
- **Shared flags:** 8 flags that every lane and the host can set, clear and wait on (`irq`, `wait irq`), so lanes can hand off work or start together in the same clock.
- **Program SRAM:** one IHP 256x16 SRAM macro per lane. Several programs can be loaded at once and started by address (`33 addr`), so the chip can switch protocols without reloading.

The full ISA, config registers and host commands are in [isa.md](isa.md). Programs are written in assembly and built with `tools/peasm.py`.

## How to test

1. Hold `HOST_CS_N` (`ui[0]`) high and reset the chip.
2. Over the host SPI port (mode 0, SCK below clk/8), pick a lane with bits 3:2 of the command byte, load a program from `firmware/` into the SRAM with `10 addr hi lo` frames, set the config registers with `20 reg hi lo`, then send `32` (restart) and `30` (run).
3. Push data with `40 hi lo` and read results with `50 00 00 00 00`.

Example: `firmware/uart_tx.pe` with CLKDIV = 65 at 60 MHz sends 115200-baud UART on GPIO0. Every byte pushed comes out as an 8N1 frame on `uio[0]` (mirrored on `uo[0]`).

Included firmware:

| File | Protocol | Notes |
|---|---|---|
| `uart_tx.pe` | UART TX, 8N1 | 8 ticks per bit |
| `spi_mode0.pe` | SPI controller, mode 0 | 3 instructions, autopull/autopush |
| `i2c_controller.pe` | I2C controller | Open-drain on GPIO0/1, clock stretching, start/stop/write/read commands through a jump table |
| `crc_bytes.pe` | CRC over a byte stream | Uses the CRC unit; any polynomial up to 32 bits |
| `usb_ls_tx.pe` | Low-speed USB packet transmitter | SYNC, PID, data, on-chip CRC16, NRZI, bit stuffing, differential D-/D+, EOP; every bit exactly 40 clocks at 60 MHz |
| `usb_ls_rx.pe` | Low-speed USB packet receiver | NRZI decode, destuffing, SE0/EOP detection, CRC16 residue check |
| `usb_ls_tx_48mhz.pe`, `usb_ls_rx_48mhz.pe` | Low-speed USB at a 48 MHz clock | 32 clocks per bit; 48 MHz is well inside the guaranteed (slow-corner) 66 MHz |
| `manchester_tx.pe` | 10BASE-T Manchester transmitter | 6 clocks per bit at 60 MHz, differential TD+/TD-, TP_IDL-style end of frame; 9 instructions |
| `ethernet_tx.pe` | 10BASE-T transmitter | Normal link pulses every 15.3 ms while idle, preamble and SFD made on chip, FCS (CRC-32) appended by the CRC unit with no gap; 27 instructions |
| `ethernet_rx.pe` | 10BASE-T frame receiver | Finds the SFD, returns the frame bytes and the CRC-32 residue for an on-chip FCS check; 20 instructions |
| `manchester_rx.pe` | 10BASE-T Manchester receiver | Hardware clock recovery from every mid-bit edge, end-of-frame marker word 0xFFFF; tested at 10 Mbit/s ±1% against an unrelated clock; 6 instructions |
| `usb_fs_tx.pe`, `usb_fs_rx.pe` | Full-speed USB (12 Mbit/s) | 5 clocks per bit at 60 MHz; TX appends the CRC16 in hardware, RX uses clock recovery, hardware destuffing and SE0 detection; tested with a sender 0.8% off |
| `can_tx.pe`, `can_rx.pe` | CAN 2.0A | Bus-idle check, bitwise arbitration (bus monitor), hardware stuffing and destuffing, CRC-15 appended and checked, ACK sent and checked; tested against a reference node, including arbitration both ways and a 1.5% clock error |
| `i2c_target.pe` | I2C target (device emulation) | Clock stretching while the host decides; START/STOP/repeated START detection; tested as a 24C02 EEPROM driven by the chip's own I2C controller lane |
| `spi_target.pe` | SPI target (device emulation), mode 0 | CS framing, replies from the FIFO, MISO released when CS is high |
| `uart_rx.pe` | UART RX, 8N1 | Framing-error bytes dropped; MIDI at 31250 baud is CLKDIV 240 |
| `ws2812.pe` | WS2812 / NeoPixel LEDs | 1.25 us bits from side-set, latch when the FIFO runs dry; 7 instructions |
| `dmx512_tx.pe` | DMX512 | Break, mark-after-break and 8N2 slots at 250 kbaud |
| `ir_tx.pe`, `ir_rx.pe` | Infrared remote codes (NEC and others) | Carrier-modulated marks from a list of mark/space lengths; receiver measures marks and spaces for the host to decode |
| `onewire.pe` | 1-Wire controller | Reset/presence, byte write and read; tested reading a DS18B20-style ROM with its CRC-8 |
| `logic_analyzer.pe` | Logic analyzer | Trigger on a rising edge, 8 pins sampled every tick |
| `swd.pe` | ARM SWD (Serial Wire Debug) host | Line reset, request/ACK, read/write data with parity, WAIT retry; tested against an ADIv5 debug port model. SWCLK up to clk/12 (5 MHz at 60 MHz) leaves the target enough time to drive SWDIO through the input synchronizer |
| `jtag.pe` | JTAG host | One generic loop: the host gives (TDI, TMS) per clock and gets TDO back, so any TAP path works; tested with an IEEE 1149.1 TAP (IDCODE, IR/DR scans, BYPASS) |
| `ps2.pe` | PS/2 keyboard/mouse host | Device-clocked, open drain on two pins; receives frames and sends commands with the inhibit / request-to-send sequence and the device's ack |
| `lin.pe` | LIN commander | Break, sync, protected ID, data; receives responder answers; tested with enhanced and classic checksums |
| `dali.pe` | DALI lighting controller | Manchester at 1200 baud in software, forward and backward frames; the receiver resyncs on every bit and tolerates the +-10% DALI timing |

## External hardware

A host to drive the SPI port (the demo board's RP2350). Whatever the protocol needs on the GPIO side: for example a USB-UART adapter for UART, an SPI device for the SPI controller, or an I2C device plus pull-up resistors (for example 4.7 kOhm to 3.3 V) on GPIO0/GPIO1 for I2C. For low-speed USB: D- on GPIO0 and D+ on GPIO1 through a USB level-shifting transceiver or series resistors, with the 1.5 kOhm pull-up on D- (device side), and a crystal-accurate 60 MHz or 48 MHz clock. For 10BASE-T: an Ethernet magnetics module (pulse transformer) with a small driver for TD+/TD- on GPIO0/GPIO1, and a comparator or line receiver from RD+/RD- to a free GPIO (for example GPIO2 with in_base = 2) for receive. The FCS is generated and checked on chip. Frames longer than about 16 bytes need the host to keep up with the line (one 16-bit word per 1.6 us), so they go through the fast port (`ui[7:3]`, `uo[4:0]`) driven by the RP2350's PIO; tested with 64-byte frames each way.
