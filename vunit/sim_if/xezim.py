# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.

"""
Interface for the xezim SystemVerilog simulator (Verilog/SystemVerilog only)
"""

from os import environ
from pathlib import Path
import logging
from ..exceptions import CompileError
from ..ostools import Process
from . import SimulatorInterface, ListOfStringOption, check_executable

LOGGER = logging.getLogger(__name__)


class XezimInterface(SimulatorInterface):
    """
    Interface for the xezim simulator

    xezim has no persistent libraries: compiling a file only parses it to
    report errors, and every simulation re-reads all source files.
    """

    name = "xezim"
    executable = environ.get("XEZIM", "xezim")

    compile_options = [ListOfStringOption("xezim.compile_flags")]
    sim_options = [ListOfStringOption("xezim.sim_flags")]

    @classmethod
    def from_args(cls, args, output_path, **kwargs):
        """
        Create instance from args namespace
        """
        prefix = cls.find_prefix()
        check_executable("XEZIM", prefix, cls.executable)
        return cls(output_path=output_path, prefix=prefix)

    @classmethod
    def find_prefix_from_path(cls):
        """
        Find first valid xezim toolchain prefix
        """
        return cls.find_toolchain([cls.executable])

    def __init__(self, output_path, prefix):
        SimulatorInterface.__init__(self, output_path, gui=False)
        self._prefix = prefix
        self._project = None

    @staticmethod
    def has_valid_exit_code():
        # VUnit's SystemVerilog runner ends a passing test with $stop, which xezim reports as exit code 1
        return False

    def setup_library_mapping(self, project):
        self._project = project

    def _tool(self):
        return str(Path(self._prefix) / self.executable)

    @staticmethod
    def _source_flags(source_file):
        flags = []
        for include_dir in source_file.include_dirs:
            flags += ["-I", str(include_dir)]
        for key, value in source_file.defines.items():
            flags += [f"-D{key}={value}"]
        return flags

    def compile_source_file_command(self, source_file):
        """
        Parse a single source file
        """
        if not source_file.is_any_verilog:
            LOGGER.error("xezim supports Verilog/SystemVerilog only, got: %s", source_file.file_type)
            raise CompileError

        cmd = [self._tool(), "--parse"]
        cmd += self._source_flags(source_file)
        cmd += source_file.compile_options.get("xezim.compile_flags", [])
        return cmd + [source_file.name]

    def simulate(self, output_path, test_suite_name, config, elaborate_only):
        """
        Simulate with config.design_unit_name as top level using generics as parameter overrides
        """
        cmd = [self._tool(), "--compile" if elaborate_only else "--simulate", "--error-exit"]
        files = [f for f in self._project.get_source_files_in_order() if f.is_any_verilog]
        for source_file in files:
            cmd += self._source_flags(source_file)
        cmd += ["-s", config.design_unit_name]
        cmd += [f"-G{name}={value}" for name, value in config.generics.items()]
        if config.sim_options.get("seed") is not None:
            cmd += [f"+seed={config.sim_options['seed']}"]
        cmd += config.sim_options.get("xezim.sim_flags", [])
        cmd += [f.name for f in files]

        print(" ".join(f"'{word}'" if " " in word else word for word in cmd))
        try:
            Process(cmd).consume_output()
        except Process.NonZeroExitCode:
            return False
        return True
