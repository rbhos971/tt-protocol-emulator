# Tests

cocotb testbenches for the protocol emulator, run with Icarus Verilog. The approach and results are in [docs/verification.md](../docs/verification.md).

| File | What |
|---|---|
| `test.py` | 81 tests: every firmware against a model of the device or bus it talks to (UART, SPI, I2C, USB, 10BASE-T, CAN, SWD, JTAG, PS/2, LIN, DALI, 1-Wire, ...), plus directed tests of the core (pipeline hazards, computed jumps, CRC, line coder, shared flags, four lanes, GPIO priority) |
| `test_driver.py` | 4 tests that run the real host driver (`host/protoemu.py`) against the RTL |
| `pe_model.py` | Clock-accurate reference model of one lane, written from `docs/isa.md` |
| `test_fuzz.py`, `tb_fuzz.v`, `Makefile.fuzz` | Differential fuzzing: random programs, configs, pin stimulus and host traffic on one lane, compared with the model every clock |
| `tb.v`, `Makefile` | Top-level testbench (the Tiny Tapeout `tt_um` wrapper with the SRAM model) |

## Running

```sh
pip install -r requirements.txt

make                                   # 85 RTL tests (test.py and test_driver.py)
make TESTCASE=test_can_arbitration     # one test
make -f Makefile.fuzz                  # fuzzing, defaults FUZZ_N=200 FUZZ_SEED=1 FUZZ_CYCLES=300
make -f Makefile.fuzz FUZZ_N=3000 FUZZ_SEED=7
```

A fuzzing failure prints the seed, case number, the fields that diverged and the program around both program counters. Replay a single case with a clock-by-clock trace:

```sh
make -f Makefile.fuzz FUZZ_N=<case+1> FUZZ_SEED=<seed> FUZZ_ONLY=<case>
```

Use the same `FUZZ_CYCLES` as the failing run, since the pin stimulus depends on it.

## Gate-level simulation

CI runs the full suite on the routed netlist after every chip build. To run it locally, harden the project, copy the gate-level netlist to `gate_level_netlist.v` here, then:

```sh
make -B GATES=yes
```

## Waveforms

`tb.v` writes `tb.fst`. Open it with `gtkwave tb.fst tb.gtkw` or `surfer tb.fst`.
