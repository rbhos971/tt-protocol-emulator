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

  wire run;
  wire restart;
  wire [7:0] start_pc;
  wire [7:0] imem_addr;
  wire cfg_we;
  wire [2:0] cfg_addr;
  wire [15:0] cfg_wdata;
  wire txf_push;
  wire [15:0] txf_wdata;
  wire txf_full;
  wire txf_empty;
  wire rxf_pop;
  wire [15:0] rxf_rdata;
  wire rxf_full;
  wire rxf_empty;
  wire stuff_err;
  wire hmiso;

  wire h_men;
  wire h_wen;
  wire [7:0] h_addr;
  wire [15:0] h_din;
  wire [15:0] sram_dout;

  wire sram_men = run ? 1'b1 : h_men;
  wire sram_wen = run ? 1'b0 : h_wen;
  wire [7:0] sram_addr = run ? imem_addr : h_addr;

  reg [7:0] pin_s1;
  reg [7:0] pin_s2;
  wire [7:0] pins_out;
  wire [7:0] pins_oe;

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
      .cfg_we(cfg_we),
      .cfg_addr(cfg_addr),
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

  pe_core u_core (
      .clk(clk),
      .rst_n(rst_n),
      .run(run),
      .restart(restart),
      .start_pc(start_pc),
      .imem_addr(imem_addr),
      .imem_rdata(sram_dout),
      .cfg_we(cfg_we),
      .cfg_addr(cfg_addr),
      .cfg_wdata(cfg_wdata),
      .txf_push(txf_push),
      .txf_wdata(txf_wdata),
      .txf_full(txf_full),
      .txf_empty(txf_empty),
      .rxf_pop(rxf_pop),
      .rxf_rdata(rxf_rdata),
      .rxf_full(rxf_full),
      .rxf_empty(rxf_empty),
      .pins_in(pin_s2),
      .pins_out(pins_out),
      .pins_oe(pins_oe),
      .stuff_err_o(stuff_err)
  );

  RM_IHPSG13_1P_256x16_c2_bm_bist sram (
      .A_CLK(clk),
      .A_MEN(sram_men),
      .A_WEN(sram_wen),
      .A_REN(sram_men & ~sram_wen),
      .A_ADDR(sram_addr),
      .A_DIN(h_din),
      .A_DLY(1'b1),
      .A_DOUT(sram_dout),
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

  assign uo_out = {hmiso, pins_out[6:0]};
  assign uio_out = pins_out;
  assign uio_oe = pins_oe;

  wire _unused = &{ena, ui_in[7:3], pins_out[7], 1'b0};

endmodule
