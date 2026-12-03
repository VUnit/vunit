-- This Source Code Form is subject to the terms of the Mozilla Public
-- License, v. 2.0. If a copy of the MPL was not distributed with this file,
-- You can obtain one at http://mozilla.org/MPL/2.0/.
--
-- Copyright (c) 2014-2026, Lars Asplund lars.anders.asplund@gmail.com

library ieee;
use ieee.std_logic_1164.all;

context work.vunit_context;
context work.com_context;
use work.bus_master_pkg.all;

entity tb_avalon_master_mixed_reads is
  generic (runner_cfg : string);
end entity;

architecture a of tb_avalon_master_mixed_reads is
  constant bus_handle : bus_master_t := new_bus(data_length => 32, address_length => 16);
  signal clk : std_logic := '0';
  signal address : std_logic_vector(15 downto 0);
  signal byteenable : std_logic_vector(3 downto 0);
  signal burstcount : std_logic_vector(3 downto 0);
  signal writedata : std_logic_vector(31 downto 0);
  signal read : std_logic;
  signal readdata : std_logic_vector(31 downto 0);
  signal readdatavalid : std_logic := '0';
begin
  clk <= not clk after 5 ns;

  dut : entity work.avalon_master
    generic map (bus_handle => bus_handle)
    port map (
      clk => clk,
      address => address,
      byteenable => byteenable,
      burstcount => burstcount,
      waitrequest => '0',
      write => open,
      writedata => writedata,
      read => read,
      readdata => readdata,
      readdatavalid => readdatavalid
    );

  responder : process
  begin
    -- Accept both commands before returning any data.
    wait until rising_edge(clk) and read = '1';
    check_equal(address, std_logic_vector'(x"0100"));
    check_equal(burstcount, std_logic_vector'("0001"));
    wait until rising_edge(clk) and read = '1';
    check_equal(address, std_logic_vector'(x"0200"));
    check_equal(burstcount, std_logic_vector'("0010"));
    wait until rising_edge(clk);

    readdata <= x"00000011";
    readdatavalid <= '1';
    wait until rising_edge(clk);
    readdata <= x"00000022";
    wait until rising_edge(clk);
    readdata <= x"00000033";
    wait until rising_edge(clk);
    readdatavalid <= '0';

    wait until rising_edge(clk) and read = '1';
    check_equal(address, std_logic_vector'(x"0300"));
    check_equal(burstcount, std_logic_vector'("0010"));
    wait until rising_edge(clk) and read = '1';
    check_equal(address, std_logic_vector'(x"0400"));
    check_equal(burstcount, std_logic_vector'("0001"));
    wait until rising_edge(clk);

    readdata <= x"00000044";
    readdatavalid <= '1';
    wait until rising_edge(clk);
    readdatavalid <= '0';
    wait until rising_edge(clk);
    readdata <= x"00000055";
    readdatavalid <= '1';
    wait until rising_edge(clk);
    readdata <= x"00000066";
    wait until rising_edge(clk);
    readdatavalid <= '0';
    wait;
  end process;

  main : process
    constant data_queue : queue_t := new_queue;
    variable single_reference, burst_reference : bus_reference_t;
    variable data : std_logic_vector(31 downto 0);
  begin
    test_runner_setup(runner, runner_cfg);
    if run("mixed single and burst reads") then
      read_bus(net, bus_handle, 16#100#, single_reference);
      burst_read_bus(net, bus_handle, 16#200#, 2, burst_reference);

      await_read_bus_reply(net, single_reference, data);
      check_equal(data, std_logic_vector'(x"00000011"), "single read data");
      await_burst_read_bus_reply(net, bus_handle, data_queue, burst_reference);
      data := pop(data_queue);
      check_equal(data, std_logic_vector'(x"00000022"), "first burst word");
      data := pop(data_queue);
      check_equal(data, std_logic_vector'(x"00000033"), "second burst word");
      check_true(is_empty(data_queue));

      burst_read_bus(net, bus_handle, 16#300#, 2, burst_reference);
      read_bus(net, bus_handle, 16#400#, single_reference);
      await_burst_read_bus_reply(net, bus_handle, data_queue, burst_reference);
      data := pop(data_queue);
      check_equal(data, std_logic_vector'(x"00000044"), "first burst word");
      data := pop(data_queue);
      check_equal(data, std_logic_vector'(x"00000055"), "second burst word");
      check_true(is_empty(data_queue));
      await_read_bus_reply(net, single_reference, data);
      check_equal(data, std_logic_vector'(x"00000066"), "single read data");
    end if;
    test_runner_cleanup(runner);
    wait;
  end process;

  test_runner_watchdog(runner, 10 us);
end architecture;
