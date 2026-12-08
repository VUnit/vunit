# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.
#
# Copyright (c) 2014-2026, Lars Asplund lars.anders.asplund@gmail.com

"""
Interface for the xezim SystemVerilog simulator (Verilog/SystemVerilog only)
"""

from os import environ, makedirs, remove
from pathlib import Path
from sys import stdout  # To avoid output catched in non-verbose mode
import logging
import shlex
import subprocess
from ..exceptions import CompileError
from ..ostools import Process
from . import SimulatorInterface, ListOfStringOption, StringOption, check_executable
from ._viewermixin import ViewerMixin

LOGGER = logging.getLogger(__name__)


class XezimInterface(SimulatorInterface, ViewerMixin):
    """
    Interface for the xezim simulator

    xezim has no persistent libraries: compiling a file only parses it to
    report errors, and every simulation re-reads all source files.

    xezim has no GUI of its own. With --gui the simulation writes an FST waveform that is opened in a viewer.
    """

    name = "xezim"
    executable = environ.get("XEZIM", "xezim")
    supports_gui_flag = True

    compile_options = [ListOfStringOption("xezim.compile_flags")]
    sim_options = [
        ListOfStringOption("xezim.sim_flags"),
        StringOption("xezim.viewer_script.gui"),
        StringOption("xezim.viewer.gui"),
    ]

    @classmethod
    def from_args(cls, args, output_path, **kwargs):
        """
        Create instance from args namespace
        """
        prefix = cls.find_prefix()
        check_executable("XEZIM", prefix, cls.executable)
        return cls(
            output_path=output_path,
            prefix=prefix,
            gui=args.gui,
            viewer_fmt=args.viewer_fmt,
            viewer_args=args.viewer_args,
            viewer=args.viewer,
        )

    @classmethod
    def find_prefix_from_path(cls):
        """
        Find first valid xezim toolchain prefix
        """
        return cls.find_toolchain([cls.executable])

    def __init__(self, output_path, prefix, *, gui=False, viewer_fmt=None, viewer_args="", viewer=None):
        SimulatorInterface.__init__(self, output_path, gui)
        if viewer_fmt not in (None, "fst"):
            LOGGER.warning("xezim writes fst waveforms only, ignoring --viewer-fmt %s", viewer_fmt)
        ViewerMixin.__init__(self, gui=gui, viewer=viewer, viewer_fmt="fst", viewer_args=viewer_args)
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
        """
        Include directory and define flags of a source file
        """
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

        wave_file = None
        if self._gui and not elaborate_only:
            script_path = Path(output_path) / self.name
            makedirs(script_path, exist_ok=True)
            wave_file = script_path / f"{config.design_unit_name}.fst"
            if wave_file.exists():
                remove(wave_file)
            cmd += ["--fst", str(wave_file)]
        cmd += [f.name for f in files]

        print(" ".join(f"'{word}'" if " " in word else word for word in cmd))
        status = True
        try:
            Process(cmd).consume_output()
        except Process.NonZeroExitCode:
            status = False

        # Also after a nonzero exit: a passing VUnit test ends with $stop, which exits 1
        if wave_file is not None:
            viewer_cmd = [self._get_viewer(config)] + shlex.split(self._viewer_args) + [str(wave_file)]
            init_file = config.sim_options.get("xezim.viewer_script.gui", None)
            if init_file is not None:
                viewer_cmd += ["--script", str(Path(init_file).resolve())]
            stdout.write(f'{" ".join(viewer_cmd)}\n')
            subprocess.call(viewer_cmd)
        return status
