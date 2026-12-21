`default_nettype none

module pe_core #(
    parameter RCV = 1,
    parameter CRC32 = 1
) (
    input wire clk,
    input wire rst_n,
    input wire run,
    input wire restart,
    input wire [7:0] start_pc,
    output wire [7:0] imem_addr,
    input wire [15:0] imem_rdata,
    input wire cfg_we,
    input wire [3:0] cfg_addr,
    input wire [15:0] cfg_wdata,
    input wire txf_push,
    input wire [15:0] txf_wdata,
    output wire txf_full,
    output wire txf_empty,
    input wire rxf_pop,
    output wire [15:0] rxf_rdata,
    output wire rxf_full,
    output wire rxf_empty,
    input wire [7:0] pins_in,
    input wire [7:0] irq_in,
    output reg [7:0] irq_set,
    output reg [7:0] irq_clr,
    output reg [7:0] pins_out,
    output reg [7:0] pins_oe,
    output wire stuff_err_o
);

  reg [15:0] clkdiv;
  reg [15:0] pinctrl;
  reg [15:0] execctrl;
  reg [15:0] shiftctrl;
  reg [15:0] pinctrl2;
  reg [15:0] crcpoly;
  reg [15:0] crcpolylo;
  reg [10:0] crcsrc;
  reg [15:0] linectrl;

  wire [2:0] out_base = pinctrl[2:0];
  wire [2:0] set_base = pinctrl[5:3];
  wire [2:0] in_base = pinctrl[8:6];
  wire [2:0] side_base = pinctrl[11:9];
  wire [1:0] side_n = pinctrl[13:12];
  wire [7:0] wrap_top = execctrl[7:0];
  wire [7:0] wrap_bot = execctrl[15:8];
  wire out_right = shiftctrl[0];
  wire in_right = shiftctrl[1];
  wire autopull = shiftctrl[2];
  wire autopush = shiftctrl[3];
  wire [4:0] pull_th = (shiftctrl[8:4] == 5'd0 || shiftctrl[8:4] > 5'd16) ? 5'd16 : shiftctrl[8:4];
  wire [4:0] push_th = (shiftctrl[13:9] == 5'd0 || shiftctrl[13:9] > 5'd16) ? 5'd16 : shiftctrl[13:9];
  wire [3:0] out_cnt = pinctrl2[3:0];
  wire [3:0] set_cnt = pinctrl2[7:4];
  wire [2:0] jmp_pin = pinctrl2[10:8];
  wire crc32 = (CRC32 != 0) && crcsrc[2];
  wire app_en = crcsrc[3];
  wire app_inv = crcsrc[4];
  wire [5:0] app_len = crcsrc[10:5];
  wire [31:0] crcpoly32 = {crcpoly, crc32 ? crcpolylo : 16'd0};
  wire lc_nrzi = linectrl[0];
  wire lc_diff = linectrl[1];
  wire [1:0] lc_stuff = linectrl[3:2];
  wire lc_man = linectrl[4];
  wire [4:0] man_half = linectrl[9:5];
  wire [4:0] man_hold = linectrl[14:10];
  reg [7:0] irq_q;
  wire [7:0] irq_v = irq_q;
  always @(posedge clk) begin
    if (!rst_n) irq_q <= 8'd0;
    else irq_q <= irq_in & ~irq_clr;
  end

  wire lc_rcv = (RCV != 0) && linectrl[15];
  wire mon_en = (RCV != 0) && pinctrl2[11];
  wire lc_on = lc_nrzi || lc_diff || (lc_stuff != 2'd0) || lc_man;
  wire tx_stuff_due = (lc_stuff == 2'd1) ? (tx_run == 3'd6) : (lc_stuff == 2'd2) ? (tx_run == 3'd5) : 1'b0;
  wire tx_stuff_bit = (lc_stuff == 2'd2) ? ~tx_last : 1'b0;
  wire rx_stuff_due = (lc_stuff == 2'd1) ? (rx_run == 3'd6) : (lc_stuff == 2'd2) ? (rx_run == 3'd5) : 1'b0;
  wire rx_stuff_bit = (lc_stuff == 2'd2) ? ~rx_last : 1'b0;

  reg [7:0] pc;
  reg [15:0] ir;
  reg ir_v;
  reg [7:0] fpc;
  reg primed;
  reg [4:0] dly;
  reg [15:0] x;
  reg [15:0] y;
  reg [15:0] isr;
  reg [15:0] osr;
  reg [4:0] isr_cnt;
  reg [4:0] osr_cnt;
  reg [31:0] crc;
  reg crc_pend;
  reg app_used;
  reg [5:0] app_rem;
  reg [31:0] app_sr;
  reg [7:0] crc_pstream;
  reg [3:0] crc_pn;
  reg tx_lvl;
  reg tx_last;
  reg [2:0] tx_run;
  reg rx_prev;
  reg rx_last;
  reg [2:0] rx_run;
  reg stuff_err;
  reg [4:0] man_tcnt;
  reg man_prev;
  reg [4:0] man_hc;
  reg [5:0] man_idle;
  reg man_bit;
  reg man_valid;
  reg man_eof;
  reg [15:0] divcnt;

  assign stuff_err_o = stuff_err;

  wire isr_full_now = (isr_cnt >= push_th);
  wire [4:0] push_room = push_th - isr_cnt;
  wire tick = (divcnt == 16'd0);
  wire active = run && primed && tick;
  wire [15:0] div_reload = (clkdiv <= 16'd1) ? 16'd0 : clkdiv - 16'd1;

  wire [15:0] txf_rdata;
  wire txf_one;
  wire rxf_one;
  reg txf_pop;
  reg rxf_push;
  reg [15:0] rxf_wdata;

  fifo u_txf (
      .clk(clk),
      .rst_n(rst_n),
      .clr(restart),
      .push(txf_push),
      .wdata(txf_wdata),
      .pop(txf_pop),
      .rdata(txf_rdata),
      .full(txf_full),
      .empty(txf_empty),
      .one(txf_one)
  );

  fifo u_rxf (
      .clk(clk),
      .rst_n(rst_n),
      .clr(restart),
      .push(rxf_push),
      .wdata(rxf_wdata),
      .pop(rxf_pop),
      .rdata(rxf_rdata),
      .full(rxf_full),
      .empty(rxf_empty),
      .one(rxf_one)
  );

  function [7:0] wpins;
    input [7:0] cur;
    input [2:0] base;
    input [3:0] cnt;
    input [15:0] v;
    integer j;
    reg [2:0] k;
    begin
      wpins = cur;
      for (j = 0; j < 8; j = j + 1) begin
        k = j[2:0] - base;
        if ({1'b0, k} < cnt) wpins[j] = v[{1'b0, k}];
      end
    end
  endfunction

  function [15:0] rpins;
    input [7:0] p;
    input [2:0] base;
    begin
      rpins = {8'd0, (p >> base) | (p << (4'd8 - {1'b0, base}))};
    end
  endfunction

  function [15:0] bitrev;
    input [15:0] v;
    integer j;
    begin
      for (j = 0; j < 16; j = j + 1) bitrev[j] = v[15 - j];
    end
  endfunction

  function [31:0] bitrev32;
    input [31:0] v;
    integer j;
    begin
      for (j = 0; j < 32; j = j + 1) bitrev32[j] = v[31 - j];
    end
  endfunction

  function [31:0] crc_step;
    input [31:0] c;
    input [31:0] poly;
    input [7:0] stream;
    input [3:0] n;
    integer k;
    reg [31:0] t;
    begin
      t = c;
      for (k = 0; k < 8; k = k + 1) begin
        if (k[3:0] < n) t = {t[30:0], 1'b0} ^ ((t[31] ^ stream[7 - k]) ? poly : 32'd0);
      end
      crc_step = t;
    end
  endfunction

  function [15:0] nmask;
    input [4:0] n;
    begin
      nmask = (n >= 5'd16) ? 16'hFFFF : ((16'd1 << n) - 16'd1);
    end
  endfunction

  wire [15:0] instr = ir;
  wire [2:0] op = instr[15:13];
  wire is_jmp = (op == 3'd0);
  wire [4:0] df = is_jmp ? {instr[12:11], 3'd0} : instr[12:8];
  wire [7:0] arg = instr[7:0];
  wire [4:0] nbits = (arg[4:0] == 5'd0 || arg[4:0] > 5'd16) ? 5'd16 : arg[4:0];

  reg [4:0] delay;
  reg [1:0] side_val;
  always @(*) begin
    case (side_n)
      2'd1: begin side_val = {1'b0, df[4]}; delay = is_jmp ? {4'd0, df[3]} : {1'b0, df[3:0]}; end
      2'd2: begin side_val = df[4:3]; delay = is_jmp ? 5'd0 : {2'b0, df[2:0]}; end
      default: begin side_val = 2'd0; delay = is_jmp ? {3'd0, df[4:3]} : df; end
    endcase
  end

  reg [4:0] dly_n;
  reg [15:0] x_n;
  reg [15:0] y_n;
  reg [15:0] isr_n;
  reg [15:0] osr_n;
  reg [4:0] isc_n;
  reg [4:0] osc_n;
  reg [31:0] crc_n;
  reg crc_pend_n;
  reg [7:0] crc_pstream_n;
  reg [15:0] crc_s16;
  wire [31:0] crc_fwd = crc_pend ? crc_step(crc, crcpoly32, crc_pstream, crc_pn) : crc;
  wire app_avail = app_en && (!app_used || app_rem != 6'd0);
  wire [31:0] app_cur = app_used ? app_sr : (out_right ? bitrev32(app_inv ? ~crc : crc) : (app_inv ? ~crc : crc));
  reg app_used_n;
  reg [5:0] app_rem_n;
  reg [31:0] app_sr_n;
  reg app_take;
  reg app_clear;
  reg [5:0] app_left;
  reg crc_plast_n;
  reg [15:0] crc_src;
  reg crc_feed;
  reg crc_right;
  reg tx_lvl_n;
  reg tx_last_n;
  reg [2:0] tx_run_n;
  reg rx_prev_n;
  reg rx_last_n;
  reg [2:0] rx_run_n;
  reg stuff_err_n;
  reg [4:0] man_tcnt_n;
  reg man_take;
  reg man_clear;
  reg rc_take;
  reg err_clear;
  reg coded;
  reg raw;
  reg line;
  reg [7:0] po_n;
  reg [7:0] oe_n;
  reg stall;
  reg jump;
  reg [7:0] jtarget;
  reg refill;
  reg [15:0] src;
  reg [15:0] data;
  reg [5:0] cnt_sum;

  always @(*) begin
    dly_n = dly;
    x_n = x;
    y_n = y;
    isr_n = isr;
    osr_n = osr;
    isc_n = isr_cnt;
    osc_n = osr_cnt;
    crc_n = crc_fwd;
    app_used_n = app_used;
    app_rem_n = app_rem;
    app_sr_n = app_sr;
    app_take = 1'b0;
    app_clear = 1'b0;
    app_left = 6'd0;
    crc_pend_n = 1'b0;
    crc_pstream_n = 8'd0;
    crc_s16 = 16'd0;
    crc_plast_n = 1'b0;
    crc_src = 16'd0;
    crc_feed = 1'b0;
    crc_right = 1'b0;
    tx_lvl_n = tx_lvl;
    tx_last_n = tx_last;
    tx_run_n = tx_run;
    rx_prev_n = rx_prev;
    rx_last_n = rx_last;
    rx_run_n = rx_run;
    stuff_err_n = stuff_err;
    man_tcnt_n = man_tcnt;
    man_take = 1'b0;
    man_clear = 1'b0;
    rc_take = 1'b0;
    err_clear = 1'b0;
    irq_set = 8'd0;
    irq_clr = 8'd0;
    coded = 1'b0;
    raw = 1'b0;
    line = 1'b0;
    po_n = pins_out;
    oe_n = pins_oe;
    txf_pop = 1'b0;
    rxf_push = 1'b0;
    rxf_wdata = isr;
    stall = 1'b0;
    jump = 1'b0;
    jtarget = 8'd0;
    refill = 1'b0;
    src = 16'd0;
    data = 16'd0;
    cnt_sum = 6'd0;
    if (active) begin
      if (dly != 5'd0) begin
        dly_n = dly - 5'd1;
      end else if (ir_v) begin
        case (op)
          3'd0: begin
            if (instr[10:8] == 3'd2) x_n = x - 16'd1;
            if (instr[10:8] == 3'd4) y_n = y - 16'd1;
          end
          3'd1: begin
            if (arg[6:5] == 2'd1) begin
              stall = (irq_v[arg[2:0]] != arg[7]);
              if (arg[7]) irq_clr[arg[2:0]] = 1'b1;
            end else begin
              src = rpins(pins_in, in_base);
              stall = (src[{1'b0, arg[2:0]}] != arg[7]);
            end
          end
          3'd2: begin
            coded = lc_on && (arg[7:5] == 3'd0) && (nbits == 5'd1);
            case (arg[7:5])
              3'd0: src = rpins(pins_in, in_base);
              3'd1: src = x;
              3'd2: src = y;
              3'd6: src = isr;
              3'd7: src = osr;
              default: src = 16'd0;
            endcase
            data = src & nmask(nbits);
            if (coded && lc_rcv) begin
              raw = rc_bit;
              data = {15'd0, rc_bit};
              if (rc_valid) rc_take = 1'b1;
              else if (!rc_eop) stall = 1'b1;
            end else if (coded && lc_man) begin
              raw = man_bit;
              data = {15'd0, man_bit};
              if (man_valid) man_take = 1'b1;
              else if (!man_eof) stall = 1'b1;
            end else if (coded) begin
              raw = lc_nrzi ? (src[0] == rx_prev) : src[0];
              rx_prev_n = src[0];
              rx_last_n = raw;
              if (lc_stuff == 2'd1) rx_run_n = raw ? rx_run + 3'd1 : 3'd0;
              else rx_run_n = (rx_run == 3'd0 || raw != rx_last) ? 3'd1 : rx_run + 3'd1;
              data = {15'd0, raw};
            end
            crc_feed = (crcsrc[1:0] == 2'd2);
            crc_right = in_right;
            crc_src = coded ? {15'd0, raw} : src;
            crc_plast_n = ~in_right;
            if (in_right) isr_n = (isr >> nbits) | (data << (5'd16 - nbits));
            else isr_n = (isr << nbits) | data;
            cnt_sum = {1'b0, isr_cnt} + {1'b0, nbits};
            isc_n = (cnt_sum > 6'd16) ? 5'd16 : cnt_sum[4:0];
            if (coded && ((lc_man && !man_valid) || (lc_rcv && !rc_valid))) begin
              isr_n = isr;
              isc_n = isr_cnt;
              crc_feed = 1'b0;
            end else if (coded && !lc_man && !lc_rcv && rx_stuff_due) begin
              if (raw != rx_stuff_bit) stuff_err_n = 1'b1;
              isr_n = isr;
              isc_n = isr_cnt;
              crc_feed = 1'b0;
            end else if (autopush && (isr_full_now || nbits >= push_room)) begin
              if (rxf_full) begin
                stall = 1'b1;
                isr_n = isr;
                isc_n = isr_cnt;
              end else begin
                rxf_push = 1'b1;
                rxf_wdata = isr_n;
                isr_n = 16'd0;
                isc_n = 5'd0;
              end
            end
          end
          3'd3: begin
            coded = lc_on && (arg[7:5] == 3'd0) && (nbits == 5'd1);
            refill = autopull && (osr_cnt >= pull_th);
            if (coded && !lc_man && tx_stuff_due) begin
              raw = tx_stuff_bit;
            end else if (refill && txf_empty && (!app_avail || crc_pend)) begin
              stall = 1'b1;
            end else begin
              app_take = refill && txf_empty;
              src = refill ? (txf_empty ? (out_right ? app_cur[15:0] : app_cur[31:16]) : txf_rdata) : osr;
              txf_pop = refill && !txf_empty;
              crc_feed = (crcsrc[1:0] == 2'd1);
              if (app_take) begin
                app_used_n = 1'b1;
                app_left = app_used ? app_rem : app_len;
                app_rem_n = (app_left > {1'b0, pull_th}) ? app_left - {1'b0, pull_th} : 6'd0;
                app_sr_n = out_right ? (app_cur >> pull_th) : (app_cur << pull_th);
              end
              crc_right = out_right;
              crc_src = src;
              if (out_right) begin
                data = src & nmask(nbits);
                osr_n = src >> nbits;
              end else begin
                data = src >> (5'd16 - nbits);
                osr_n = src << nbits;
              end
              cnt_sum = (refill ? 6'd0 : {1'b0, osr_cnt}) + {1'b0, nbits};
              osc_n = (cnt_sum > 6'd16) ? 5'd16 : cnt_sum[4:0];
              raw = data[0];
              case (arg[7:5])
                3'd0: po_n = wpins(pins_out, out_base, out_cnt, data);
                3'd1: x_n = data;
                3'd2: y_n = data;
                3'd4: oe_n = wpins(pins_oe, out_base, out_cnt, data);
                3'd5: begin jump = 1'b1; jtarget = data[7:0]; end
                default: ;
              endcase
            end
            if (coded && !stall && lc_man) begin
              line = ~raw;
              tx_lvl_n = raw;
              man_tcnt_n = man_half;
              po_n = wpins(pins_out, out_base, lc_diff ? 4'd2 : 4'd1, {14'd0, ~line, line});
            end else if (coded && !stall) begin
              line = lc_nrzi ? (raw ? tx_lvl : ~tx_lvl) : raw;
              tx_lvl_n = line;
              tx_last_n = raw;
              if (lc_stuff == 2'd1) tx_run_n = raw ? tx_run + 3'd1 : 3'd0;
              else tx_run_n = (tx_run == 3'd0 || raw != tx_last) ? 3'd1 : tx_run + 3'd1;
              po_n = wpins(pins_out, out_base, lc_diff ? 4'd2 : 4'd1, {14'd0, ~line, line});
            end
          end
          3'd4: begin
            if (!arg[7]) begin
              if (rxf_full) begin
                if (arg[6]) stall = 1'b1;
                else begin isr_n = 16'd0; isc_n = 5'd0; end
              end else begin
                rxf_push = 1'b1;
                rxf_wdata = isr;
                isr_n = 16'd0;
                isc_n = 5'd0;
              end
            end else begin
              if (txf_empty) begin
                if (arg[6]) stall = 1'b1;
                else begin osr_n = x; osc_n = 5'd0; end
              end else begin
                txf_pop = 1'b1;
                osr_n = txf_rdata;
                osc_n = 5'd0;
              end
            end
          end
          3'd5: begin
            case (arg[2:0])
              3'd0: src = rpins(pins_in, in_base);
              3'd1: src = x;
              3'd2: src = y;
              3'd3: src = isr;
              3'd4: src = osr;
              3'd6: src = (arg[4:3] == 2'd3) ? crc[15:0] : crc[31:16];
              3'd7: src = {13'd0, mon_err, man_eof | rc_eop, stuff_err | rc_serr};
              default: src = 16'd0;
            endcase
            if (arg[2:0] == 3'd6 && crc_pend) stall = 1'b1;
            if (arg[7:5] == 3'd7) app_clear = 1'b1;
            case (arg[4:3])
              2'd1: data = ~src;
              2'd2: data = bitrev(src);
              default: data = src;
            endcase
            case (arg[7:5])
              3'd0: po_n = wpins(pins_out, out_base, out_cnt, data);
              3'd1: x_n = data;
              3'd2: y_n = data;
              3'd3: begin isr_n = data; isc_n = 5'd0; end
              3'd4: begin osr_n = data; osc_n = 5'd0; end
              3'd5: oe_n = wpins(pins_oe, out_base, out_cnt, data);
              3'd6: begin jump = 1'b1; jtarget = data[7:0]; end
              3'd7: crc_n = {data, crc32 ? data : 16'd0};
              default: ;
            endcase
          end
          3'd6: begin
            case (arg[7:5])
              3'd0: po_n = wpins(pins_out, set_base, set_cnt, {11'd0, arg[4:0]});
              3'd1: x_n = {11'd0, arg[4:0]};
              3'd2: y_n = {11'd0, arg[4:0]};
              3'd3: begin
                tx_lvl_n = arg[0];
                rx_prev_n = arg[0];
                tx_last_n = 1'b0;
                rx_last_n = 1'b0;
                tx_run_n = 3'd0;
                rx_run_n = 3'd0;
                if (arg[1]) begin
                  stuff_err_n = 1'b0;
                  err_clear = 1'b1;
                end
                man_clear = 1'b1;
                man_tcnt_n = 5'd0;
              end
              3'd4: oe_n = wpins(pins_oe, set_base, set_cnt, {11'd0, arg[4:0]});
              default: ;
            endcase
          end
          3'd7: begin
            if (arg[6]) irq_clr[arg[2:0]] = 1'b1;
            else irq_set[arg[2:0]] = 1'b1;
          end
          default: ;
        endcase
        if (stall) begin
          irq_set = 8'd0;
          irq_clr = 8'd0;
          x_n = x;
          y_n = y;
          isr_n = isr;
          osr_n = osr;
          isc_n = isr_cnt;
          osc_n = osr_cnt;
          oe_n = pins_oe;
          txf_pop = 1'b0;
          rxf_push = 1'b0;
          po_n = pins_out;
          crc_n = crc_fwd;
          tx_lvl_n = tx_lvl;
          tx_last_n = tx_last;
          tx_run_n = tx_run;
          rx_prev_n = rx_prev;
          rx_last_n = rx_last;
          rx_run_n = rx_run;
          stuff_err_n = stuff_err;
          man_tcnt_n = man_tcnt;
          man_take = 1'b0;
          man_clear = 1'b0;
          rc_take = 1'b0;
          err_clear = 1'b0;
          app_used_n = app_used;
          app_rem_n = app_rem;
          app_sr_n = app_sr;
          app_take = 1'b0;
          app_clear = 1'b0;
        end else begin
          if (crc_feed) begin
            crc_pend_n = 1'b1;
            crc_s16 = crc_right ? bitrev(crc_src) : crc_src;
            crc_pstream_n = crc_plast_n ? (crc_s16[7:0] << ((nbits >= 5'd8) ? 4'd0 : (4'd8 - nbits[3:0]))) : crc_s16[15:8];
          end
          dly_n = delay;
        end
        if (side_n != 2'd0) po_n = wpins(po_n, side_base, {2'b0, side_n}, {14'd0, side_val});
      end
      if (man_tcnt != 5'd0 && man_tcnt_n == man_tcnt) begin
        man_tcnt_n = man_tcnt - 5'd1;
        if (man_tcnt == 5'd1) po_n = wpins(po_n, out_base, lc_diff ? 4'd2 : 4'd1, {14'd0, ~tx_lvl, tx_lvl});
      end
    end
  end

  // Two-stage fetch: ir holds the executing instruction, the SRAM output holds the
  // next one (at fpc). The fetch address is the successor of whichever instruction
  // executes next, with jump conditions evaluated on the state that instruction
  // will see (forwarded from the executing instruction when it completes now).
  function [7:0] succ;
    input [13:0] w;
    input [7:0] p;
    input x0, xnz, y0, ynz, pin, osre, xney;
    reg c;
    begin
      case (w[10:8])
        3'd0: c = 1'b1;
        3'd1: c = x0;
        3'd2: c = xnz;
        3'd3: c = y0;
        3'd4: c = ynz;
        3'd5: c = pin;
        3'd6: c = osre;
        default: c = xney;
      endcase
      if (w[13:11] == 3'd0 && c) succ = w[7:0];
      else succ = (p == wrap_top) ? wrap_bot : p + 8'd1;
    end
  endfunction

  wire complete = active && (dly == 5'd0) && ir_v && !stall;
  wire redirect = complete && jump;
  wire adv = (complete && !jump) || (run && primed && !ir_v);
  wire txf_empty_n = txf_empty ? !txf_push : (txf_one && txf_pop && !txf_push);
  wire stuff_due_n = (lc_stuff == 2'd1) ? (tx_run_n == 3'd6) : (lc_stuff == 2'd2) ? (tx_run_n == 3'd5) : 1'b0;
  wire app_avail_n = app_en && !app_clear && (!app_used_n || app_rem_n != 6'd0);
  wire osre_n = (osc_n < pull_th) || (autopull && (!txf_empty_n || app_avail_n)) || stuff_due_n;
  wire osre_c = (osr_cnt < pull_th) || (autopull && (!txf_empty || app_avail)) || tx_stuff_due;
  wire jpin = pins_in[jmp_pin];
  wire [7:0] fa_adv = `ifdef SYNTHESIS succ( `else succ_w(wrap_top, wrap_bot, `endif {imem_rdata[15:13], imem_rdata[10:0]}, fpc, x_n == 16'd0, x_n != 16'd0, y_n == 16'd0, y_n != 16'd0, jpin, osre_n, x_n != y_n);
  wire [7:0] fa_hold = `ifdef SYNTHESIS succ( `else succ_w(wrap_top, wrap_bot, `endif {ir[15:13], ir[10:0]}, pc, x == 16'd0, x != 16'd0, y == 16'd0, y != 16'd0, jpin, osre_c, x != y);
  wire [7:0] fa = redirect ? jtarget : adv ? fa_adv : ir_v ? fa_hold : fpc;
  assign imem_addr = fa;

  wire man_in = pins_in[in_base];
  reg man_seen;

  reg [4:0] rc_ph;
  reg rc_edge;
  reg rc_nprev;
  reg [2:0] rc_run;
  reg rc_last;
  reg rc_bit;
  reg rc_valid;
  reg rc_serr;
  reg mon_err;
  reg rc_eop;
  reg rc_armed;
  wire rc_dm = pins_in[in_base + 3'd1];
  wire rc_e = (man_in != rc_edge);
  wire [4:0] rc_inc = rc_ph + 5'd1;
  wire [4:0] rc_phc = rc_e ? 5'd0 : ((rc_inc >= man_half) ? 5'd0 : rc_inc);
  wire rc_samp = lc_rcv && tick && run && (rc_armed || rc_e) && (rc_phc == man_hold);
  wire rc_rb = lc_nrzi ? (man_in == rc_nprev) : man_in;
  wire rc_due = (lc_stuff == 2'd1) ? (rc_run == 3'd6) : (lc_stuff == 2'd2) ? (rc_run == 3'd5) : 1'b0;
  wire rc_sbit = (lc_stuff == 2'd2) ? ~rc_last : 1'b0;
  wire tx_pin = pins_out[out_base];

  always @(posedge clk) begin
    if (!rst_n || restart || man_clear) begin
      if (!rst_n || restart) begin
        rc_ph <= 5'd0;
        rc_edge <= man_in;
      end else if (lc_rcv && tick && run) begin
        rc_edge <= man_in;
        rc_ph <= rc_phc;
      end
      rc_eop <= 1'b0;
      rc_armed <= 1'b0;
      rc_nprev <= (!rst_n || restart) ? 1'b0 : rx_prev_n;
      rc_run <= 3'd0;
      rc_last <= 1'b0;
      rc_valid <= 1'b0;
      rc_bit <= 1'b0;
      if (!rst_n || restart || err_clear) begin
        rc_serr <= 1'b0;
        mon_err <= 1'b0;
      end
    end else begin
      if (lc_rcv && tick && run) begin
        rc_edge <= man_in;
        rc_ph <= rc_phc;
        if (rc_e) rc_armed <= 1'b1;
      end
      if (rc_take) rc_valid <= 1'b0;
      if (rc_samp && lc_diff && !man_in && !rc_dm) begin
        rc_eop <= 1'b1;
      end else if (rc_samp) begin
        rc_nprev <= man_in;
        rc_last <= rc_rb;
        if (mon_en && man_in != tx_pin) mon_err <= 1'b1;
        if (rc_due) begin
          if (rc_rb != rc_sbit) rc_serr <= 1'b1;
          rc_run <= (lc_stuff == 2'd1) ? {2'd0, rc_rb} : 3'd1;
        end else begin
          if (lc_stuff == 2'd1) rc_run <= rc_rb ? rc_run + 3'd1 : 3'd0;
          else rc_run <= (rc_run == 3'd0 || rc_rb != rc_last) ? 3'd1 : rc_run + 3'd1;
          rc_bit <= rc_rb;
          rc_valid <= 1'b1;
        end
      end
    end
  end

  always @(posedge clk) begin
    if (!rst_n || restart || man_clear) begin
      man_prev <= man_in;
      man_hc <= 5'd0;
      man_idle <= 6'd0;
      man_bit <= 1'b0;
      man_valid <= 1'b0;
      man_eof <= 1'b0;
      man_seen <= 1'b0;
    end else begin
      man_prev <= man_in;
      if (man_hc != 5'd0) man_hc <= man_hc - 5'd1;
      if (man_take) man_valid <= 1'b0;
      if (lc_man && man_in != man_prev && man_hc == 5'd0) begin
        man_bit <= man_in;
        man_valid <= 1'b1;
        man_hc <= man_hold;
        man_idle <= 6'd0;
        man_seen <= 1'b1;
        man_eof <= 1'b0;
      end else begin
        if (man_idle != 6'd63) man_idle <= man_idle + 6'd1;
        if (lc_man && man_seen && man_idle > {man_hold, 1'b0}) man_eof <= 1'b1;
      end
    end
  end

  always @(posedge clk) begin
    if (!rst_n) begin
      clkdiv <= 16'd0;
      pinctrl <= 16'd0;
      execctrl <= 16'h00FF;
      shiftctrl <= 16'h0003;
      pinctrl2 <= 16'd0;
      crcpoly <= 16'd0;
      crcpolylo <= 16'd0;
      crcsrc <= 11'd0;
      linectrl <= 16'd0;
    end else if (cfg_we) begin
      case (cfg_addr)
        4'd0: clkdiv <= cfg_wdata;
        4'd1: pinctrl <= cfg_wdata;
        4'd2: execctrl <= cfg_wdata;
        4'd3: shiftctrl <= cfg_wdata;
        4'd4: pinctrl2 <= cfg_wdata;
        4'd5: crcpoly <= cfg_wdata;
        4'd6: crcsrc <= cfg_wdata[10:0];
        4'd7: linectrl <= cfg_wdata;
        4'd8: crcpolylo <= cfg_wdata;
        default: ;
      endcase
    end
  end

  always @(posedge clk) begin
    if (!rst_n || restart) begin
      pc <= restart ? start_pc : 8'd0;
      fpc <= restart ? start_pc : 8'd0;
      ir <= 16'd0;
      ir_v <= 1'b0;
      primed <= 1'b0;
      dly <= 5'd0;
      x <= 16'd0;
      y <= 16'd0;
      isr <= 16'd0;
      osr <= 16'd0;
      isr_cnt <= 5'd0;
      osr_cnt <= 5'd16;
      crc <= 32'd0;
      app_used <= 1'b1;
      app_rem <= 6'd0;
      app_sr <= 32'd0;
      crc_pend <= 1'b0;
      crc_pstream <= 8'd0;
      crc_pn <= 4'd0;
      tx_lvl <= 1'b1;
      tx_last <= 1'b0;
      tx_run <= 3'd0;
      rx_prev <= 1'b1;
      rx_last <= 1'b0;
      rx_run <= 3'd0;
      stuff_err <= 1'b0;
      man_tcnt <= 5'd0;
      divcnt <= 16'd0;
      pins_out <= 8'd0;
      pins_oe <= 8'd0;
    end else begin
      primed <= run;
      if (run && primed) divcnt <= tick ? div_reload : divcnt - 16'd1;
      fpc <= fa;
      if (adv) begin
        pc <= fpc;
        ir <= imem_rdata;
        ir_v <= 1'b1;
      end else if (redirect) begin
        ir_v <= 1'b0;
      end
      dly <= dly_n;
      x <= x_n;
      y <= y_n;
      isr <= isr_n;
      osr <= osr_n;
      isr_cnt <= isc_n;
      osr_cnt <= osc_n;
      crc <= crc_n;
      if (app_clear) begin
        app_used <= 1'b0;
        app_rem <= 6'd0;
      end else begin
        app_used <= app_used_n;
        app_rem <= app_rem_n;
      end
      app_sr <= app_sr_n;
      crc_pend <= crc_pend_n;
      crc_pstream <= crc_pstream_n;
      crc_pn <= (nbits >= 5'd8) ? 4'd8 : nbits[3:0];
      tx_lvl <= tx_lvl_n;
      tx_last <= tx_last_n;
      tx_run <= tx_run_n;
      rx_prev <= rx_prev_n;
      rx_last <= rx_last_n;
      rx_run <= rx_run_n;
      stuff_err <= stuff_err_n;
      man_tcnt <= man_tcnt_n;
      pins_out <= po_n;
      pins_oe <= oe_n;
    end
  end

  wire _unused = &{rxf_one, pinctrl[15:14], shiftctrl[15:14], pinctrl2[15:12], 1'b0};

`ifndef SYNTHESIS
  // simulation only: succ() with the wrap bounds as arguments, so a continuous assignment
  // re-evaluates when EXECCTRL changes (synthesis sees succ() and is unaffected)
  function [7:0] succ_w;
    input [7:0] wt;
    input [7:0] wb;
    input [13:0] w;
    input [7:0] p;
    input x0, xnz, y0, ynz, pin, osre, xney;
    reg c;
    begin
      case (w[10:8])
        3'd0: c = 1'b1;
        3'd1: c = x0;
        3'd2: c = xnz;
        3'd3: c = y0;
        3'd4: c = ynz;
        3'd5: c = pin;
        3'd6: c = osre;
        default: c = xney;
      endcase
      if (w[13:11] == 3'd0 && c) succ_w = w[7:0];
      else succ_w = (p == wt) ? wb : p + 8'd1;
    end
  endfunction
`endif
endmodule
