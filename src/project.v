/*
 * Copyright (c) 2026 Rohan Bhosale
 * SPDX-License-Identifier: Apache-2.0
 */

`default_nettype none

module tt_um_rbhos971_protoemu (
    input wire [7:0] ui_in,
    output wire [7:0] uo_out,
    input wire [7:0] uio_in,
    output wire [7:0] uio_out,
    output wire [7:0] uio_oe,
    input wire ena,
    input wire clk,
    input wire rst_n
);

  wire [3:0] run;
  wire [3:0] restart;
  wire [7:0] start_pc;
  wire [1:0] hlane;
  wire cfg_we;
  wire [3:0] cfg_addr;
  wire fp_we;
  wire [3:0] fp_cfg;
  wire fp_push;
  wire [15:0] fp_wdata;
  wire fp_pop;
  wire [1:0] fp_lane;
  wire fp_active;
  wire [4:0] fp_uo;
  wire [7:0] hirq_set;
  wire [7:0] hirq_clr;
  reg [7:0] irq_flags;
  wire [31:0] lane_irq_set;
  wire [31:0] lane_irq_clr;
  wire [7:0] irq_set_all = lane_irq_set[7:0] | lane_irq_set[15:8] | lane_irq_set[23:16] | lane_irq_set[31:24] | hirq_set;
  wire [7:0] irq_clr_all = lane_irq_clr[7:0] | lane_irq_clr[15:8] | lane_irq_clr[23:16] | lane_irq_clr[31:24] | hirq_clr;

  always @(posedge clk) begin
    if (!rst_n) irq_flags <= 8'd0;
    else irq_flags <= (irq_flags & ~irq_clr_all) | irq_set_all;
  end
  wire [15:0] cfg_wdata;
  wire txf_push;
  wire [15:0] txf_wdata;
  wire [3:0] txf_full;
  wire [3:0] txf_empty;
  wire rxf_pop;
  wire [63:0] rxf_rdata;
  wire [3:0] rxf_full;
  wire [3:0] rxf_empty;
  wire [3:0] stuff_err;
  wire hmiso;

  wire h_men;
  wire h_wen;
  wire [7:0] h_addr;
  wire [15:0] h_din;
  wire [63:0] sram_dout;
  wire [31:0] imem_addr;
  wire [31:0] lane_out;
  wire [31:0] lane_oe;

  reg [7:0] pin_s1;
  reg [7:0] pin_s2;

  always @(posedge clk) begin
    pin_s1 <= uio_in;
    pin_s2 <= pin_s1;
  end

  host_if u_host (
      .clk(clk),
      .rst_n(rst_n),
      .hcs_n(ui_in[0]),
      .hsck(ui_in[1]),
      .hmosi(ui_in[2]),
      .hmiso(hmiso),
      .run(run),
      .restart(restart),
      .start_pc(start_pc),
      .lane(hlane),
      .cfg_we(cfg_we),
      .cfg_addr(cfg_addr),
      .fp_we(fp_we),
      .fp_cfg(fp_cfg),
      .hirq_set(hirq_set),
      .hirq_clr(hirq_clr),
      .irq_flags(irq_flags),
      .cfg_wdata(cfg_wdata),
      .txf_push(txf_push),
      .txf_wdata(txf_wdata),
      .txf_full(txf_full),
      .txf_empty(txf_empty),
      .rxf_pop(rxf_pop),
      .rxf_rdata(rxf_rdata),
      .rxf_full(rxf_full),
      .rxf_empty(rxf_empty),
      .stuff_err(stuff_err),
      .sram_men(h_men),
      .sram_wen(h_wen),
      .sram_addr(h_addr),
      .sram_din(h_din),
      .sram_dout(sram_dout)
  );

  fastport u_fast (
      .clk(clk),
      .rst_n(rst_n),
      .cfg(fp_cfg),
      .cfg_we(fp_we),
      .pins(ui_in[7:3]),
      .tx_full(txf_full[fp_lane]),
      .rx_empty(rxf_empty[fp_lane]),
      .rx_head(rxf_rdata[{fp_lane, 4'd0} +: 16]),
      .push(fp_push),
      .wdata(fp_wdata),
      .pop(fp_pop),
      .lane(fp_lane),
      .active(fp_active),
      .uo(fp_uo)
  );

  genvar i;
  generate
    for (i = 0; i < 4; i = i + 1) begin : g_lane
      wire sel = (hlane == i);
      wire fsel = (fp_lane == i);
      pe_core #(.RCV(1), .CRC32(i < 2)) u_core (
          .clk(clk),
          .rst_n(rst_n),
          .run(run[i]),
          .restart(restart[i]),
          .start_pc(start_pc),
          .imem_addr(imem_addr[i*8 +: 8]),
          .imem_rdata(sram_dout[i*16 +: 16]),
          .cfg_we(cfg_we & sel),
          .cfg_addr(cfg_addr),
          .cfg_wdata(cfg_wdata),
          .txf_push((txf_push & sel) | (fp_push & fsel)),
          .txf_wdata((fp_push & fsel) ? fp_wdata : txf_wdata),
          .txf_full(txf_full[i]),
          .txf_empty(txf_empty[i]),
          .rxf_pop((rxf_pop & sel) | (fp_pop & fsel)),
          .rxf_rdata(rxf_rdata[i*16 +: 16]),
          .rxf_full(rxf_full[i]),
          .rxf_empty(rxf_empty[i]),
          .pins_in(pin_s2),
          .irq_in(irq_flags),
          .irq_set(lane_irq_set[i*8 +: 8]),
          .irq_clr(lane_irq_clr[i*8 +: 8]),
          .pins_out(lane_out[i*8 +: 8]),
          .pins_oe(lane_oe[i*8 +: 8]),
          .stuff_err_o(stuff_err[i])
      );
    end
  endgenerate

  wire h_sel0 = (hlane == 2'd0);
  wire men0 = run[0] ? 1'b1 : (h_men & h_sel0);
  wire wen0 = run[0] ? 1'b0 : (h_wen & h_sel0);
  wire [7:0] addr0 = run[0] ? imem_addr[7:0] : h_addr;

  RM_IHPSG13_1P_256x16_c2_bm_bist sram0 (
      .A_CLK(clk),
      .A_MEN(men0),
      .A_WEN(wen0),
      .A_REN(men0 & ~wen0),
      .A_ADDR(addr0),
      .A_DIN(h_din),
      .A_DLY(1'b1),
      .A_DOUT(sram_dout[15:0]),
      .A_BM(16'hFFFF),
      .A_BIST_CLK(1'b0),
      .A_BIST_EN(1'b0),
      .A_BIST_MEN(1'b0),
      .A_BIST_WEN(1'b0),
      .A_BIST_REN(1'b0),
      .A_BIST_ADDR(8'd0),
      .A_BIST_DIN(16'd0),
      .A_BIST_BM(16'd0)
  );

  wire h_sel1 = (hlane == 2'd1);
  wire men1 = run[1] ? 1'b1 : (h_men & h_sel1);
  wire wen1 = run[1] ? 1'b0 : (h_wen & h_sel1);
  wire [7:0] addr1 = run[1] ? imem_addr[15:8] : h_addr;

  RM_IHPSG13_1P_256x16_c2_bm_bist sram1 (
      .A_CLK(clk),
      .A_MEN(men1),
      .A_WEN(wen1),
      .A_REN(men1 & ~wen1),
      .A_ADDR(addr1),
      .A_DIN(h_din),
      .A_DLY(1'b1),
      .A_DOUT(sram_dout[31:16]),
      .A_BM(16'hFFFF),
      .A_BIST_CLK(1'b0),
      .A_BIST_EN(1'b0),
      .A_BIST_MEN(1'b0),
      .A_BIST_WEN(1'b0),
      .A_BIST_REN(1'b0),
      .A_BIST_ADDR(8'd0),
      .A_BIST_DIN(16'd0),
      .A_BIST_BM(16'd0)
  );

  wire h_sel2 = (hlane == 2'd2);
  wire men2 = run[2] ? 1'b1 : (h_men & h_sel2);
  wire wen2 = run[2] ? 1'b0 : (h_wen & h_sel2);
  wire [7:0] addr2 = run[2] ? imem_addr[23:16] : h_addr;

  RM_IHPSG13_1P_256x16_c2_bm_bist sram2 (
      .A_CLK(clk),
      .A_MEN(men2),
      .A_WEN(wen2),
      .A_REN(men2 & ~wen2),
      .A_ADDR(addr2),
      .A_DIN(h_din),
      .A_DLY(1'b1),
      .A_DOUT(sram_dout[47:32]),
      .A_BM(16'hFFFF),
      .A_BIST_CLK(1'b0),
      .A_BIST_EN(1'b0),
      .A_BIST_MEN(1'b0),
      .A_BIST_WEN(1'b0),
      .A_BIST_REN(1'b0),
      .A_BIST_ADDR(8'd0),
      .A_BIST_DIN(16'd0),
      .A_BIST_BM(16'd0)
  );

  wire h_sel3 = (hlane == 2'd3);
  wire men3 = run[3] ? 1'b1 : (h_men & h_sel3);
  wire wen3 = run[3] ? 1'b0 : (h_wen & h_sel3);
  wire [7:0] addr3 = run[3] ? imem_addr[31:24] : h_addr;

  RM_IHPSG13_1P_256x16_c2_bm_bist sram3 (
      .A_CLK(clk),
      .A_MEN(men3),
      .A_WEN(wen3),
      .A_REN(men3 & ~wen3),
      .A_ADDR(addr3),
      .A_DIN(h_din),
      .A_DLY(1'b1),
      .A_DOUT(sram_dout[63:48]),
      .A_BM(16'hFFFF),
      .A_BIST_CLK(1'b0),
      .A_BIST_EN(1'b0),
      .A_BIST_MEN(1'b0),
      .A_BIST_WEN(1'b0),
      .A_BIST_REN(1'b0),
      .A_BIST_ADDR(8'd0),
      .A_BIST_DIN(16'd0),
      .A_BIST_BM(16'd0)
  );

  wire [7:0] oe0 = lane_oe[7:0];
  wire [7:0] oe1 = lane_oe[15:8];
  wire [7:0] oe2 = lane_oe[23:16];
  wire [7:0] oe3 = lane_oe[31:24];
  wire [7:0] gpio_out = (oe0 & lane_out[7:0]) | (~oe0 & oe1 & lane_out[15:8]) | (~oe0 & ~oe1 & oe2 & lane_out[23:16]) | (~oe0 & ~oe1 & ~oe2 & oe3 & lane_out[31:24]);
  wire [7:0] gpio_oe = oe0 | oe1 | oe2 | oe3;

  assign uo_out = fp_active ? {hmiso, gpio_out[6:5], fp_uo} : {hmiso, gpio_out[6:0]};
  assign uio_out = gpio_out;
  assign uio_oe = gpio_oe;

  wire _unused = &{ena, ui_in[7:3], gpio_out[7], 1'b0};

endmodule
