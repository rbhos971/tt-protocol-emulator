# Writing firmware

A protocol on this chip is a short assembly program plus a few configuration registers. This page walks through the ideas with real programs from [`firmware/`](../firmware), from a two-instruction SPI controller up to device-clocked and multi-lane protocols. The full instruction reference is in [isa.md](isa.md).

## The toolchain

- **Assembler:** `python3 tools/peasm.py firmware/uart_tx.pe` prints the 16-bit words. `tools/peasm.py` also exposes `assemble(text)`, which returns the words, labels, wrap points and side-set width.
- **Images for the host:** `python3 tools/build_images.py` assembles every file in `firmware/` into `host/fw_images.py`, labels included.
- **Host driver:** [`host/protoemu.py`](../host/protoemu.py) loads an image into a lane and sets it up in one call:

```python
from protoemu import ProtoEmu, pinctrl, pinctrl2, shiftctrl
from fw_images import IMAGES

emu = ProtoEmu(transport)                     # SPI to the chip
emu.setup_lane(0, IMAGES["uart_tx"], clkdiv=65, pins=pinctrl(out_base=0, set_base=0),
               pins2=pinctrl2(1, 1), shift=shiftctrl(out_right=1))
for b in b"hello":
    emu.push(b)                               # each word becomes one 8N1 frame on GPIO0
```

- **Tests:** a new protocol should come with a cocotb test against a model of the other side, like the ones in [`test/test.py`](../test/test.py).

## 1. Timing is in the program text

Every instruction takes exactly one tick plus its delay (`[n]`). A tick is every CLKDIV clocks. So timing can be read straight off the program. Here is UART TX, 8N1, at 8 ticks per bit:

```
    set pindirs, 1          ; TX pin is an output
    set pins, 1             ; idle high
.wrap_target
    pull block              ; wait for a byte from the host
    set x, 7                ; 8 data bits
    set pins, 0 [7]         ; start bit: 1 + 7 = 8 ticks
bitloop:
    out pins, 1 [6]         ; data bit, LSB first: 1 + 6 ...
    jmp x-- bitloop         ; ... + 1 = 8 ticks per bit
    set pins, 1 [7]         ; stop bit: 8 ticks (pull adds idle time if the FIFO is empty)
.wrap
```

At 60 MHz, CLKDIV = 65 gives 60 MHz / (65 x 8) = 115,385 baud, 0.16% from 115,200. `.wrap` jumps back to `.wrap_target` for free, with no `jmp` instruction and no tick.

## 2. Side-set and autopush/autopull

A side-set pin changes in the same tick as any instruction. With autopull and autopush at 8 bits, the FIFOs refill and drain the shift registers by themselves. Together they make SPI mode 0 two instructions:

```
.side_set 1                     ; one side-set pin: SCK
    set pindirs, 3 side 0
.wrap_target
    out pins, 1 side 0 [1]      ; MOSI changes while SCK is low
    in pins, 1 side 1 [1]       ; sample MISO as SCK rises
.wrap
```

Each SCK period is 4 ticks. A byte goes out and a byte comes back with no per-byte code at all.

## 3. Pulse widths from delays

A WS2812 LED reads the width of each high pulse: about 0.4 us high for a 0, 0.8 us for a 1, in a 1.25 us bit. With CLKDIV 5 at 60 MHz (one tick = 83 ns), a bit is 15 ticks, and the program is the timing diagram:

```
.side_set 1
    set pindirs, 1 side 0
.wrap_target
bit:
    out x, 1 side 0 [4]         ; low tail of the previous bit, then read the next bit
    jmp !x zero side 1 [1]      ; rising edge
    nop side 1 [6]              ; a 1 stays high longer
    jmp bit side 1
zero:
    nop side 1 [2]              ; a 0 goes low early
    nop side 0 [4]
.wrap
```

When the host stops pushing, `out` stalls with the line low, which is exactly the WS2812 latch.

## 4. Command handlers through a jump table

Protocols with several kinds of transactions (SWD requests, 1-Wire reset/read/write, LIN headers) use `out pc, 8`. The host pushes a word whose low byte is a handler's address and whose high byte is an argument. The lane jumps there, with no decoding:

```
top:
    pull block
    out pc, 8               ; jump to the handler named in the word
raw:                        ; handler: send n raw bits (line reset, idle cycles)
    ...
req:                        ; handler: send a request, read the ACK
    ...
```

The assembler exports the labels, so the host driver uses `IMAGES["swd"]["labels"]["req"]` and never hard-codes addresses.

## 5. Let the hardware do the bit-level work

Where firmware cannot keep up, the line coder and CRC unit do it, and the program stays simple. The full-speed USB transmitter (12 Mbit/s, 5 ticks per bit at 60 MHz) is 13 instructions. NRZI, bit stuffing, differential D+/D- and the CRC16 at the end of the packet all happen in hardware:

```
bit:
    out pins, 1 [3]         ; one bit per 5 ticks; stuff bits are inserted by the coder
    jmp !osre bit           ; until the FIFO, and then the appended CRC, run out
    set pins, 0 [9]         ; end of packet: SE0 for two bits
    set pins, 1 [4]         ; then J
```

The same pattern gives CAN (stuffing, CRC-15, clock recovery for receive) and 10BASE-T (Manchester, CRC-32 appended as the FCS).

## 6. Following someone else's clock

A lane can follow an external clock as easily as it generates one. On PS/2, the keyboard drives the clock, and the lane reads a bit on each falling edge:

```
rb:
    wait 0 pin 7            ; keyboard pulls CLK low: DATA is valid
    in pins, 1
    wait 1 pin 7
    jmp x-- rb              ; 11 bits: start, 8 data, parity, stop
    push block
```

Open-drain lines are done with `pindirs`. The pin's output value stays 0, and setting its direction to output pulls the line low. Releasing it lets the pull-up win. The same idea gives I2C (both controller and target), 1-Wire and the PS/2 request-to-send.

For protocols where the receiver must recover the clock from the data (CAN, full-speed USB), turn on clock recovery in LINECTRL, and each `in pins, 1` waits for the next recovered bit.

## 7. Several lanes working together

The eight shared flags let lanes coordinate in hardware. Three lanes waiting on the same flag all start in the same clock:

```
    wait 1 irq 6            ; every lane runs this
    set pins, 1             ; and all three pins rise in the same clock
```

A lane can also pass a token: `irq set 0` on one lane, `wait 1 irq 0` on another (which consumes the flag). The tests use this for a two-lane ping-pong with an exact, fixed round-trip time. The host can set and clear flags too, so it can release several lanes at once.

## Protocols the hardware was not designed for

The main judging question is whether the chip can be reprogrammed for protocols it wasn't built for. These were written after the v6 hardware was finished, with no hardware change, each tested against a model of the device:

| Firmware | Protocol | How it fits the existing hardware |
|---|---|---|
| `swd.pe` | ARM Serial Wire Debug | Side-set clock, handler table, turnaround with `pindirs`, parity computed by the host |
| `jtag.pe` | IEEE 1149.1 JTAG | One generic 3-instruction loop: the host gives (TDI, TMS) per clock, so any TAP path works |
| `ps2.pe` | PS/2 keyboard and mouse | Device-clocked with `wait pin`, open drain on two pins, request-to-send with a timed inhibit |
| `lin.pe` | LIN (automotive) | UART-style bits plus a timed break, responder answers received in the same program |
| `dali.pe` | DALI (lighting) | Manchester at 1200 baud in software, resyncing on every mid-bit edge to tolerate ±10% timing |

DALI is a useful example. The chip has a hardware Manchester decoder, but its holdoff counter was sized for 10 Mbit/s and cannot wait a DALI half-bit (417 us). The program decodes Manchester in software instead: it samples the first half of each bit, waits for the mid-bit edge to resync, and records the new level. Nine instructions replace a hardware block that doesn't fit this protocol.

The same is true of most of the firmware written in the v6 round (WS2812, DMX512, NEC infrared, 1-Wire, UART receive, the logic analyzer and the I2C and SPI target modes). They use only the core instruction set, with no protocol-specific hardware.

## Adding a protocol

1. Write `firmware/<name>.pe`. Put the pin, CLKDIV, SHIFTCTRL and LINECTRL settings in the header comment, as the existing files do.
2. Count ticks per bit from the program text, and choose CLKDIV for your clock.
3. Write a cocotb test with a model of the device, written from the protocol spec, and check timing as well as data.
4. Run `python3 tools/build_images.py` so the host driver can load it.
