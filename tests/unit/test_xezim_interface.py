# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.
#
# Copyright (c) 2014-2026, Lars Asplund lars.anders.asplund@gmail.com

"""
Test the xezim interface
"""

import os
import unittest
from pathlib import Path
from shutil import rmtree
from unittest import mock
from tests.unit.test_test_bench import Entity
from vunit.sim_if.xezim import XezimInterface
from vunit.project import Project
from vunit.ostools import Process, renew_path, write_file
from vunit.exceptions import CompileError
from vunit.configuration import Configuration

XEZIM = str(Path("prefix") / "xezim")


class TestXezimInterface(unittest.TestCase):
    """
    Test the xezim interface
    """

    def setUp(self):
        self.output_path = str(Path(__file__).parent / "test_xezim_interface_out")
        renew_path(self.output_path)
        self.cwd = os.getcwd()
        os.chdir(self.output_path)
        write_file("a.sv", "")
        write_file("b.sv", "")
        self.project = Project()
        self.project.add_library("lib", "lib_path")

    def tearDown(self):
        os.chdir(self.cwd)
        if Path(self.output_path).exists():
            rmtree(self.output_path)

    def _config(self, **kwargs):
        """
        A configuration of the module tb
        """
        design_unit = Entity("tb", file_name=str(Path("b.sv")))
        design_unit.is_entity = False
        design_unit.is_module = True
        return Configuration("name", design_unit, **kwargs)

    def test_compile_parses_a_file_with_its_include_dirs_defines_and_flags(self):
        simif = XezimInterface(prefix="prefix", output_path="")
        source_file = self.project.add_source_file(
            "a.sv", "lib", file_type="systemverilog", include_dirs=["inc"], defines={"A": "1"}
        )
        source_file.compile_options["xezim.compile_flags"] = ["-uvm"]
        self.assertEqual(
            simif.compile_source_file_command(source_file),
            [XEZIM, "--parse", "-I", "inc", "-DA=1", "-uvm", "a.sv"],
        )

    def test_compile_of_a_vhdl_file_fails(self):
        simif = XezimInterface(prefix="prefix", output_path="")
        write_file("file.vhd", "")
        self.project.add_source_file("file.vhd", "lib", file_type="vhdl")
        self.assertRaises(CompileError, simif.compile_project, self.project)

    def test_the_exit_code_of_a_simulation_is_not_used(self):
        # A passing VUnit SystemVerilog test ends with $stop, which xezim reports as exit code 1
        self.assertFalse(XezimInterface.has_valid_exit_code())

    def _simulate(self, simif, config, elaborate_only=False, exit_code=0):
        """
        Simulate with a mocked xezim process, return the status and the command
        """
        simif.setup_library_mapping(self.project)
        with mock.patch("vunit.sim_if.xezim.Process") as process:
            process.NonZeroExitCode = Process.NonZeroExitCode
            if exit_code:
                process.return_value.consume_output.side_effect = Process.NonZeroExitCode
            status = simif.simulate("output", "suite", config, elaborate_only)
        return status, process.call_args[0][0]

    def test_simulate_runs_the_top_level_with_generics_over_all_files_in_order(self):
        simif = XezimInterface(prefix="prefix", output_path="")
        self.project.add_source_file("a.sv", "lib", file_type="systemverilog", include_dirs=["inc"])
        self.project.add_source_file("b.sv", "lib", file_type="verilog", defines={"B": "2"})
        config = self._config(
            generics={"runner_cfg": "a : b,c", "w": "8"},
            sim_options={"seed": "3", "xezim.sim_flags": ["-uvm"]},
        )
        status, cmd = self._simulate(simif, config)
        self.assertTrue(status)
        self.assertEqual(
            cmd,
            [XEZIM, "--simulate", "--error-exit"]
            + ["-I", "inc", "-DB=2"]
            + ["-s", "tb", "-Grunner_cfg=a : b,c", "-Gw=8", "+seed=3", "-uvm", "a.sv", "b.sv"],
        )

    def test_elaborate_only_compiles_without_simulating(self):
        simif = XezimInterface(prefix="prefix", output_path="")
        self.project.add_source_file("b.sv", "lib", file_type="systemverilog")
        _, cmd = self._simulate(simif, self._config(), elaborate_only=True)
        self.assertEqual(cmd[:3], [XEZIM, "--compile", "--error-exit"])

    def test_simulate_returns_false_on_a_nonzero_exit_code(self):
        simif = XezimInterface(prefix="prefix", output_path="")
        self.project.add_source_file("b.sv", "lib", file_type="systemverilog")
        status, _ = self._simulate(simif, self._config(), exit_code=1)
        self.assertFalse(status)

    @mock.patch("vunit.sim_if.xezim.subprocess.call", autospec=True)
    @mock.patch.object(XezimInterface, "find_executable", return_value=["viewer"])
    def test_gui_writes_an_fst_and_opens_it_in_the_viewer_also_after_a_nonzero_exit(self, _find, call):
        simif = XezimInterface(prefix="prefix", output_path="", gui=True, viewer="viewer", viewer_args="-x")
        self.project.add_source_file("b.sv", "lib", file_type="systemverilog")
        status, cmd = self._simulate(simif, self._config(), exit_code=1)
        wave_file = str(Path("output") / "xezim" / "tb.fst")
        self.assertFalse(status)
        self.assertEqual(cmd[cmd.index("--fst") + 1], wave_file)
        call.assert_called_once_with(["viewer", "-x", wave_file])

    @mock.patch("vunit.sim_if.xezim.subprocess.call", autospec=True)
    def test_no_fst_and_no_viewer_without_gui(self, call):
        simif = XezimInterface(prefix="prefix", output_path="")
        self.project.add_source_file("b.sv", "lib", file_type="systemverilog")
        _, cmd = self._simulate(simif, self._config())
        self.assertNotIn("--fst", cmd)
        call.assert_not_called()

    def test_prefix_is_a_read_only_property(self):
        simif = XezimInterface(prefix="prefix", output_path="")
        self.assertEqual(simif.prefix, "prefix")
        self.assertRaises(AttributeError, setattr, simif, "prefix", "other")
