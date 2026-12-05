module sink(input wire d);
endmodule

module signals(
    input logic b, c, clk, rst_n, sync_reset, fast_clk, clear,
    output wire a,
    output logic q_async, q_ff, q_sync, q_neg, q_fast, q_comb
);
    sink u_sink(.d(a));

    assign a = b & c;

    always @(posedge clk or negedge rst_n) begin
        if (!rst_n)
            q_async <= 1'b0;
        else
            q_async <= b;
    end

    always_ff @(negedge rst_n or posedge clk) begin
        if (!rst_n) q_ff <= 1'b0;
        else q_ff <= c;
    end

    always @(posedge clk) begin
        if (sync_reset) q_sync <= 1'b0;
        else q_sync <= b & c;
    end

    always @(negedge clk)
        q_neg <= c;

    always @(posedge fast_clk or posedge clear) begin
        if (clear) q_fast <= 1'b0;
        else q_fast <= c;
    end

    always @(*) q_comb = b | c;
endmodule
