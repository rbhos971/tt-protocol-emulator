"""Differential fuzzing: random programs on one lane, RTL vs the reference model (pe_model.py),
compared every clock. Run with: make -f Makefile.fuzz [FUZZ_N=500] [FUZZ_SEED=1]"""

import os
import random

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import FallingEdge, ReadOnly, RisingEdge

from pe_model import Lane

CYCLES = int(os.environ.get("FUZZ_CYCLES", "300"))
N = int(os.environ.get("FUZZ_N", "200"))
SEED = int(os.environ.get("FUZZ_SEED", "1"))
ONLY = int(os.environ.get("FUZZ_ONLY", "-1"))
TRACE = ONLY >= 0

FIELDS = ("x", "y", "isr", "osr", "isc", "osc", "po", "oe", "ntx", "nrx", "flags")


def rand_instr(r, plen):
    op = r.choices(range(8), weights=[20, 6, 12, 14, 8, 16, 12, 8])[0]
    df = r.getrandbits(5) if r.random() < 0.5 else 0
    if op == 0:
        cond = r.randrange(8)
        tgt = r.randrange(plen) if r.random() < 0.9 else r.randrange(256)
        return (r.getrandbits(2) << 11) | (cond << 8) | tgt
    if op == 1:
        src = 1 if r.random() < 0.3 else 0
        pol = r.getrandbits(1) if src == 0 else (1 if r.random() < 0.4 else 0)
        arg = (pol << 7) | (src << 5) | r.randrange(8)
    elif op == 2:
        arg = (r.choice((0, 1, 2, 3, 6, 7)) << 5) | r.getrandbits(5)
    elif op == 3:
        dst = r.choices(range(8), weights=[6, 4, 4, 2, 3, 1, 1, 1])[0]
        arg = (dst << 5) | r.getrandbits(5)
    elif op == 4:
        block = 1 if r.random() < 0.2 else 0
        arg = (r.getrandbits(1) << 7) | (block << 6)
    elif op == 5:
        dst = r.choices(range(8), weights=[4, 5, 5, 4, 4, 2, 1, 1])[0]
        arg = (dst << 5) | (r.randrange(4) << 3) | r.randrange(8)
    elif op == 6:
        arg = (r.choice((0, 1, 2, 4, 5, 7)) << 5) | r.getrandbits(5)
    else:
        arg = (r.getrandbits(1) << 6) | r.randrange(8)
    return (op << 13) | (df << 8) | arg


def rand_case(r):
    plen = r.randrange(2, 40)
    mem = [rand_instr(r, plen) for _ in range(256)]
    bot = r.randrange(plen)
    top = r.randrange(bot, plen) if r.random() < 0.8 else r.randrange(256)
    if r.random() < 0.1:
        bot = top = 0       # wrap on the start address (found a sim/synthesis mismatch in succ())
    cfg = {
        0: r.choice((0, 1, 1, 1, 2, 3, 5)),
        1: r.getrandbits(12) | (r.randrange(3) << 12),
        2: (bot << 8) | top,
        3: r.getrandbits(14),
        4: r.getrandbits(11),
        6: r.getrandbits(1) << 2,
    }
    tx = [r.getrandbits(16) for _ in range(r.randrange(9))]
    rate = r.choice((0, 0, 0.05, 0.2, 0.5))
    host = [((r.getrandbits(16) if r.random() < rate else None), r.random() < rate) for _ in range(CYCLES + 1)]
    hold = r.choice((1, 1, 2, 5))
    pins, v = [], r.getrandbits(8)
    for c in range(CYCLES + 1):
        if c % hold == 0:
            v = r.getrandbits(8) if r.random() < 0.7 else v ^ (1 << r.randrange(8))
        pins.append(v)
    return mem, cfg, tx, pins, host


def rtl_state(core):
    return dict(x=int(core.x.value), y=int(core.y.value), isr=int(core.isr.value), osr=int(core.osr.value),
                isc=int(core.isr_cnt.value), osc=int(core.osr_cnt.value), po=int(core.pins_out.value),
                oe=int(core.pins_oe.value), ntx=int(core.u_txf.count.value), nrx=int(core.u_rxf.count.value))


def disasm(w):
    op = w >> 13
    return f"{w:04x} {['jmp','wait','in','out','pp','mov','set','irq'][op]} df={(w >> 8) & 31:2d} arg={w & 0xff:02x}"


async def run_case(dut, k, case):
    mem, cfg, tx, pins, host = case
    core = dut.u_core
    await FallingEdge(dut.clk)
    dut.run.value = 0
    dut.txf_push.value = 0
    dut.rxf_pop.value = 0
    dut.rst_n.value = 0
    await FallingEdge(dut.clk)
    dut.rst_n.value = 1
    for i, w in enumerate(mem):
        dut.mem[i].value = w
    for a, v in cfg.items():
        dut.cfg_we.value, dut.cfg_addr.value, dut.cfg_wdata.value = 1, a, v
        await FallingEdge(dut.clk)
    dut.cfg_we.value = 0
    for w in tx:
        dut.txf_push.value, dut.txf_wdata.value = 1, w
        await FallingEdge(dut.clk)
    dut.txf_push.value = 0
    dut.restart.value = 0
    model = Lane(mem, cfg, tx)
    if TRACE:
        await ReadOnly()
        dut._log.info(f"execctrl={int(core.execctrl.value):#06x} pinctrl={int(core.pinctrl.value):#06x} shiftctrl={int(core.shiftctrl.value):#06x} clkdiv={int(core.clkdiv.value)}")
        await FallingEdge(dut.clk)
    dut.pins_in.value = pins[0]
    dut.run.value = 1
    prev = pins[0]
    for c in range(CYCLES):
        dut.pins_in.value = pins[c]
        hp, hq = host[c]
        dut.txf_push.value, dut.txf_wdata.value = (1, hp) if hp is not None else (0, 0)
        dut.rxf_pop.value = int(hq)
        if TRACE and c < 4:
            await ReadOnly()
            dut._log.info(f"  pre-edge c={c}: imem_addr={int(core.imem_addr.value)} adv={int(core.adv.value)} rdata={int(dut.rdata.value):04x} wrap_top={int(core.wrap_top.value)} wrap_bot={int(core.wrap_bot.value)} fpc={int(core.fpc.value)}")
        await RisingEdge(dut.clk)
        await ReadOnly()
        model.step(pins[c], prev, hp, hq)
        prev = pins[c]
        got = rtl_state(core)
        if TRACE:
            dut._log.info(f"c={c} rtl pc={int(core.pc.value)} ir={int(core.ir.value):04x} irv={int(core.ir_v.value)} dly={int(core.dly.value)} fpc={int(core.fpc.value)} | model pc={model.pc} dly={model.dly} valid={model.valid} | osr {got['osr']:#x}/{model.osr:#x}")
        got["flags"] = int(dut.flags.value)
        want = model.state()
        bad = [f for f in FIELDS if got[f] != want[f]]
        if bad:
            pcm = model.pc
            lines = [f"case {k} (seed {SEED}) diverged at clock {c}: " +
                     ", ".join(f"{f} rtl={got[f]:#x} model={want[f]:#x}" for f in bad),
                     f"cfg {dict((a, hex(v)) for a, v in cfg.items())} tx={[hex(t) for t in tx]}",
                     f"rtl pc={int(core.pc.value)} ir={int(core.ir.value):04x} model pc={pcm} dly={model.dly}"]
            for a in sorted(set([pcm, int(core.pc.value)])):
                for i in range(max(0, a - 3), min(256, a + 3)):
                    lines.append(f"  {i:3d}: {disasm(mem[i])}")
            raise AssertionError("\n".join(lines))
        await FallingEdge(dut.clk)
    return model


@cocotb.test()
async def test_fuzz_core_vs_model(dut):
    """Random programs and configs: the lane matches the reference model in every clock."""
    cocotb.start_soon(Clock(dut.clk, 16, unit="ns").start())
    for s in ("run", "restart", "cfg_we", "cfg_addr", "cfg_wdata", "txf_push", "txf_wdata", "rxf_pop", "pins_in"):
        getattr(dut, s).value = 0
    dut.rst_n.value = 0
    r = random.Random(SEED)
    for k in range(N):
        case = rand_case(r)
        if ONLY < 0 or k == ONLY:
            await run_case(dut, k, case)
    dut._log.info(f"{N} random programs x {CYCLES} clocks matched (seed {SEED})")


@cocotb.test()
async def test_wrap_written_before_run(dut):
    """Wrap bounds written after the program is in place must take effect on the very first fetch.
    (The fuzzer found that succ() read wrap_top/wrap_bot as globals, so RTL simulation kept the reset
    value until another input changed: a simulation/synthesis mismatch.)"""
    cocotb.start_soon(Clock(dut.clk, 16, unit="ns").start())
    for s_ in ("run", "restart", "cfg_we", "cfg_addr", "cfg_wdata", "txf_push", "txf_wdata", "rxf_pop", "pins_in"):
        getattr(dut, s_).value = 0
    cases = [
        # the case the fuzzer found (seed 11 #1529): mov osr, pins with side-set and delay at the wrap point
        ([0xBD80, 0x6A13, 0xC011, 0x7215, 0x1D00] + [0xC05F] * 251,
         {0: 1, 1: 0x17B5, 2: 0x0000, 3: 0x32B2, 4: 0x04B0, 6: 4}),
        ([0xA029] + [0xC05F] * 255, {2: 0x0000}),
        ([0xA029] * 4 + [0xC05F] * 252, {2: 0x0003}),
    ]
    for k, (mem, cfg) in enumerate(cases):
        # pins held at 0: no input change to make the simulator re-evaluate the fetch logic by luck
        pins = [0] * (CYCLES + 1)
        host = [(None, False)] * (CYCLES + 1)
        m = await run_case(dut, f"wrap{k}", (mem, cfg, [], pins, host))
        assert m.pc < 4, "never leaves the wrapped loop"
