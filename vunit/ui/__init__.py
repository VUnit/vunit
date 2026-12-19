# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.
#
# Copyright (c) 2014-2026, Lars Asplund lars.anders.asplund@gmail.com

# pylint: disable=too-many-lines

"""
Public VUnit User Interface (UI)
"""

import csv
import sys
import traceback
import logging
import json
import os
import ast
import pickle
from typing import Iterable, List, Optional, Set, Union
from pathlib import Path
from fnmatch import fnmatch
from glob import glob

from ..database import PickledDataBase, DataBase
from .. import ostools
from ..vunit_cli import VUnitCLI, _create_argument_parser
from ..sim_if.factory import SIMULATOR_FACTORY
from ..sim_if import SimulatorInterface
from ..sim_if.hooks import SimulatorHooks
from ..color_printer import COLOR_PRINTER, NO_COLOR_PRINTER

from ..project import Project
from ..exceptions import CompileError
from ..location_preprocessor import LocationPreprocessor
from ..check_preprocessor import CheckPreprocessor
from ..parsing.encodings import HDL_FILE_ENCODING
from ..builtins import Builtins
from ..packages import add_package as add_vunit_package
from ..vhdl_standard import VHDL, VHDLStandard
from ..test.bench_list import TestBenchList
from ..test.report import TestReport
from ..test.runner import TestRunner
from ..test.list import TestList
from ..dependency_graph import CircularDependencyException

from .common import LOGGER, TEST_OUTPUT_PATH, select_vhdl_standard, check_not_empty
from .source import SourceFile, SourceFileList
from .library import Library, LibraryList
from .results import Results


def _find_run_script_path() -> Optional[Path]:
    """
    Return the path of the run script, the file Python was started with, or None if Python was
    not started with a script file, for example with python -c or in an interactive session.
    """
    main_file = getattr(sys.modules.get("__main__"), "__file__", None)
    if main_file is None or not Path(main_file).is_file():
        return None
    return Path(main_file).resolve()


class VUnit(object):  # pylint: disable=too-many-instance-attributes, too-many-public-methods
    """
    The public interface of VUnit

    :example:

    .. code-block:: python

       from vunit import VUnit
    """

    @classmethod
    def from_argv(
        cls,
        argv=None,
        vhdl_standard: Optional[str] = None,
    ):
        """
        Create VUnit instance from command line arguments.

        :param argv: Use explicit argv instead of actual command line argument
        :param vhdl_standard: The VHDL standard used to compile files,
                              if None the VUNIT_VHDL_STANDARD environment variable is used
        :returns: A :class:`.VUnit` object instance

        :example:

          .. code-block:: python

             from vunit import VUnit
             prj = VUnit.from_argv()
             prj.add_vhdl_builtins()

        .. IMPORTANT::
          As of VUnit v5, option ``compile_builtins`` is removed.
          VHDL users need to call method :meth:`add_vhdl_builtins` explicitly in order to preserve the
          functionality.
          See :vunit_issue:`777`.
        """
        # Simulator packages added later may bring command line arguments of their own. Parse what is known
        # now (no prefix matching, it would take their options for built-in ones) and strictly once selected.
        args, _ = _create_argument_parser(add_help=False, allow_abbrev=False).parse_known_args(argv)
        vunit_obj = cls.from_args(args, vhdl_standard=vhdl_standard)
        vunit_obj._argv = sys.argv[1:] if argv is None else list(argv)  # pylint: disable=protected-access
        return vunit_obj

    @classmethod
    def from_args(
        cls,
        args,
        vhdl_standard: Optional[str] = None,
    ):
        """
        Create VUnit instance from args namespace.
        Intended for users who adds custom command line options.
        See :class:`vunit.vunit_cli.VUnitCLI` class to learn about
        adding custom command line options.

        :param args: The parsed argument namespace object
        :param vhdl_standard: The VHDL standard used to compile files,
                              if None the VUNIT_VHDL_STANDARD environment variable is used
        :returns: A :class:`.VUnit` object instance

        .. IMPORTANT::
          As of VUnit v5, option ``compile_builtins`` is removed.
          VHDL users need to call method :meth:`add_vhdl_builtins` explicitly in order to preserve the
          functionality.
          See :vunit_issue:`777`.
        """
        return cls(args, vhdl_standard=vhdl_standard)

    @staticmethod
    def _make_test_filter(args, test_patterns):
        "Create test filter function from test patterns."

        def test_filter(name, attribute_names):
            keep = any(fnmatch(name, pattern) for pattern in test_patterns)

            if args.with_attributes is not None:
                keep = keep and set(args.with_attributes).issubset(attribute_names)

            if args.without_attributes is not None:
                keep = keep and set(args.without_attributes).isdisjoint(attribute_names)
            return keep

        return test_filter

    def __init__(
        self,
        args,
        vhdl_standard: Optional[str] = None,
    ):
        self._args = args
        self._argv: Optional[List[str]] = None  # Set by from_argv to parse again when the simulator is selected
        self._simulator_selected = False
        self._run_script_path = _find_run_script_path()

        # The simulator hooks registered by the packages of this project
        self._simulator_hooks = SimulatorHooks()

        self._vhdl_standard: VHDLStandard = select_vhdl_standard(vhdl_standard)

        self._preprocessors = []  # type: ignore

        # Needs the simulator only when something is added, which selects it
        self._builtins = Builtins(self, self._vhdl_standard)

        self._database_version = (11, sys.version)
        self._pickled_database_version = (self._database_version[0], pickle.HIGHEST_PROTOCOL)

        self._dependency_graph = None
        self._include_in_test_pattern: Optional[Iterable[Union[str, Path]]] = None
        self._exclude_from_test_pattern: Optional[Iterable[Union[str, Path]]] = None
        self._latest_dependency_updates = None
        self._test_history = None

    def _select_simulator(self):
        """
        Select the simulator and create what depends on it, once. Called by the first use of the
        simulator, such that packages providing simulators can be added until then.
        """
        # pylint: disable=attribute-defined-outside-init
        if self._simulator_selected:
            return
        self._simulator_selected = True

        # Everything depending on the command line is set up here since simulator packages
        # can add arguments until the simulator is selected
        if self._argv is not None:
            self._args = VUnitCLI().parse_args(argv=self._argv)
        args = self._args

        self._configure_logging(args.log_level)
        self._output_path = str(Path(args.output_path).resolve())
        self._printer = NO_COLOR_PRINTER if args.no_color else COLOR_PRINTER
        self._test_filter = self._make_test_filter(args, args.test_patterns)
        self._create_output_path(args.clean)
        self._database = self._create_database()
        self._test_bench_list = TestBenchList(database=self._database)

        self._simulator_class_ = SIMULATOR_FACTORY.select_simulator()

        # Use default simulator options if no simulator was present
        if self._simulator_class_ is None:
            simulator_class = SimulatorInterface
            self._simulator_output_path_ = str(Path(self._output_path) / "none")
        else:
            simulator_class = self._simulator_class_
            self._simulator_output_path_ = str(Path(self._output_path) / simulator_class.name)

        self._project_ = Project(
            database=self._database,
            depend_on_package_body=simulator_class.package_users_depend_on_bodies,
        )
        self._builtins.create_vunit_lib()

    def __getattr__(self, name):
        # State set up when the simulator is selected
        if name in ("_output_path", "_printer", "_test_filter", "_database", "_test_bench_list"):
            if not self.__dict__.get("_simulator_selected", True):
                self._select_simulator()
                return getattr(self, name)
        raise AttributeError(f"{type(self).__name__!r} object has no attribute {name!r}")

    @property
    def _simulator_class(self):
        self._select_simulator()
        return self._simulator_class_

    @property
    def _simulator_output_path(self):
        self._select_simulator()
        return self._simulator_output_path_

    @property
    def _project(self):
        self._select_simulator()
        return self._project_

    def _create_database(self):
        """
        Create a persistent database to store expensive parse results

        Check for Python version used to create the database is the
        same as the running python instance or re-create
        """
        project_database_file_name = str(Path(self._output_path) / "project_database")
        create_new = False
        key = b"version"
        version = str(self._database_version).encode()
        database = None
        try:
            database = DataBase(project_database_file_name)
            create_new = (key not in database) or (database[key] != version)
        except KeyboardInterrupt as exk:
            raise KeyboardInterrupt from exk
        except:  # pylint: disable=bare-except
            traceback.print_exc()
            create_new = True

        if create_new:
            database = DataBase(project_database_file_name, new=True)
        database[key] = version

        return PickledDataBase(database)

    @staticmethod
    def _configure_logging(log_level):
        """
        Configure logging based on log_level string
        """
        level = getattr(logging, log_level.upper())
        logging.basicConfig(filename=None, format="%(levelname)7s - %(message)s", level=level)

    def _which_vhdl_standard(self, vhdl_standard: Optional[str]) -> VHDLStandard:
        """
        Return default vhdl_standard if the argument is None
        The argument is a string from the user
        """
        if vhdl_standard is None:
            return self._vhdl_standard

        return VHDL.standard(vhdl_standard)

    def add_external_library(self, library_name, path: Union[str, Path], vhdl_standard: Optional[str] = None):
        """
        Add an externally compiled library as a black-box

        :param library_name: The name of the external library
        :param path: The path to the external library file or directory
        :param vhdl_standard: The VHDL standard used to compile files,
                              if None the VUNIT_VHDL_STANDARD environment variable is used
        :returns: The created :class:`.Library` object

        :example:

        .. code-block:: python

           prj.add_external_library("unisim", "path/to/unisim/")

        """

        resolved_path = Path(path).resolve()
        if resolved_path.is_file():
            directory = resolved_path.parent
            file_name = resolved_path.name
        else:
            directory = resolved_path
            file_name = None

        self._project.add_library(
            library_name, directory, self._which_vhdl_standard(vhdl_standard), is_external=True, file_name=file_name
        )
        return self.library(library_name)

    def add_source_files_from_csv(self, project_csv_path: Union[str, Path], vhdl_standard: Optional[str] = None):
        """
        Add a project configuration, mapping all the libraries and files

        :param project_csv_path: path to csv project specification, each line contains the name
                                 of the library and the path to one file 'lib_name,filename'
                                 note that all filenames are relative to the parent folder of the
                                 csv file
        :param vhdl_standard: The VHDL standard used to compile files,
                              if None, the VUNIT_VHDL_STANDARD environment variable is used
        :returns: A list of files (:class:`.SourceFileList`) that were added

        """
        libs: Set[str] = set()
        files = SourceFileList([])

        ppath = Path(project_csv_path)

        with ppath.open("r", encoding="utf-8") as csv_path_file:
            for row in csv.reader(csv_path_file):
                if len(row) == 2:
                    lib_name = row[0].strip()
                    no_normalized_file = row[1].strip()
                    file_name_ = str((ppath.parent / no_normalized_file).resolve())
                    lib = self.library(lib_name) if lib_name in libs else self.add_library(lib_name)
                    libs.add(lib_name)
                    file_ = lib.add_source_file(file_name_, vhdl_standard=vhdl_standard)
                    files.append(file_)
                elif len(row) > 2:
                    LOGGER.error("More than one library and one file in csv description")
        return files

    def add_library(
        self,
        library_name: str,
        vhdl_standard: Optional[str] = None,
        allow_duplicate: Optional[bool] = False,
    ):
        """
        Add a library managed by VUnit.

        :param library_name: The name of the library
        :param vhdl_standard: The VHDL standard used to compile files,
                              if None the VUNIT_VHDL_STANDARD environment variable is used
        :param allow_duplicate: Set to True to allow the same library
                                to be added multiple times. Subsequent additions will just
                                return the previously created library.
        :returns: The created :class:`.Library` object

        :example:

        .. code-block:: python

           library = prj.add_library("lib")

        """
        standard = self._which_vhdl_standard(vhdl_standard)
        path = Path(self._simulator_output_path) / "libraries" / library_name
        if not self._project.has_library(library_name):
            self._project.add_library(library_name, str(path.resolve()), standard)
        elif not allow_duplicate:
            raise ValueError(f"Library {library_name!s} already added. Use allow_duplicate to ignore this error.")
        return self.library(library_name)

    def library(self, library_name: str):
        """
        Get a library

        :param library_name: The name of the library
        :returns: A :class:`.Library` object
        """
        if not self._project.has_library(library_name):
            raise KeyError(library_name)
        return Library(library_name, self, self._project, self._test_bench_list)

    def get_libraries(
        self,
        pattern="*",
        allow_empty: Optional[bool] = False,
    ):
        """
        Get a list of libraries

        :param pattern: A wildcard pattern matching the library name
        :param allow_empty: To disable an error if no labraries matched the pattern
        :returns: A :class:`.LibraryList` object
        """
        results = []

        for library in self._project.get_libraries():
            if not fnmatch(library.name, pattern):
                continue

            results.append(self.library(library.name))

        check_not_empty(results, allow_empty, f"Pattern {pattern} did not match any library")

        return LibraryList(results)

    def set_attribute(self, name: str, value: str, allow_empty: Optional[bool] = False):
        """
        Set a value of attribute in all |configurations|

        :param name: The name of the attribute
        :param value: The value of the attribute
        :param allow_empty: To disable an error when no test benches were found

        :example:

        .. code-block:: python

           prj.set_attribute(".foo", "bar")

        .. note::
           Only affects test benches added *before* the attribute is set.
        """
        test_benches = self._test_bench_list.get_test_benches()
        for test_bench in check_not_empty(test_benches, allow_empty, "No test benches found"):
            test_bench.set_attribute(name, value)

    def set_generic(self, name: str, value: str, allow_empty: Optional[bool] = False):
        """
        Set a value of generic in all |configurations|

        :param name: The name of the generic
        :param value: The value of the generic
        :param allow_empty: To disable an error when no test benches were found

        :example:

        .. code-block:: python

           prj.set_generic("data_width", 16)

        .. note::
           Only affects test benches added *before* the generic is set.
        """
        test_benches = self._test_bench_list.get_test_benches()
        for test_bench in check_not_empty(test_benches, allow_empty, "No test benches found"):
            test_bench.set_generic(name.lower(), value)

    def set_parameter(self, name: str, value: str, allow_empty: Optional[bool] = False):
        """
        Set value of parameter in all |configurations|

        :param name: The name of the parameter
        :param value: The value of the parameter
        :param allow_empty: To disable an error when no test benches were found

        :example:

        .. code-block:: python

           prj.set_parameter("data_width", 16)

        .. note::
           Only affects test benches added *before* the parameter is set.
        """
        test_benches = self._test_bench_list.get_test_benches()
        for test_bench in check_not_empty(test_benches, allow_empty, "No test benches found"):
            test_bench.set_generic(name, value)

    def set_sim_option(
        self,
        name: str,
        value: str,
        allow_empty: Optional[bool] = False,
        overwrite: Optional[bool] = True,
    ):
        """
        Set simulation option in all |configurations|

        :param name: |simulation_options|
        :param value: The value of the simulation option
        :param allow_empty: To disable an error when no test benches were found
        :param overwrite: To overwrite the option or append to the existing value

        :example:

        .. code-block:: python

           prj.set_sim_option("ghdl.a_flags", ["--no-vital-checks"])

        .. note::
           Only affects test benches added *before* the option is set.
        """
        test_benches = self._test_bench_list.get_test_benches()
        for test_bench in check_not_empty(test_benches, allow_empty, "No test benches found"):
            test_bench.set_sim_option(name, value, overwrite)

    def set_compile_option(self, name: str, value: str, allow_empty: Optional[bool] = False):
        """
        Set compile option of all files

        :param name: |compile_option|
        :param value: The value of the compile option
        :param allow_empty: To disable an error when no source files were found

        :example:

        .. code-block:: python

           prj.set_compile_option("ghdl.a_flags", ["--no-vital-checks"])


        .. note::
           Only affects files added *before* the option is set.
        """
        source_files = self._project.get_source_files_in_order()
        for source_file in check_not_empty(source_files, allow_empty, "No source files found"):
            source_file.set_compile_option(name, value)

    def add_compile_option(self, name: str, value: str, allow_empty: Optional[bool] = False):
        """
        Add compile option to all files

        :param name: |compile_option|
        :param value: The value of the compile option
        :param allow_empty: To disable an error when no source files were found

        .. note::
           Only affects files added *before* the option is set.
        """
        source_files = self._project.get_source_files_in_order()
        for source_file in check_not_empty(source_files, allow_empty, "No source files found"):
            source_file.add_compile_option(name, value)

    def get_source_file(self, file_name: Union[str, Path], library_name: Optional[str] = None):
        """
        Get a source file

        :param file_name: The name of the file as a relative or absolute path
        :param library_name: The name of a specific library to search if not all libraries
        :returns: A :class:`.SourceFile` object
        """

        fstr = str(file_name)

        files = self.get_source_files(fstr, library_name, allow_empty=True)
        if len(files) > 1:
            raise ValueError(f"Found file named '{fstr!s}' in multiple-libraries, " "add explicit library_name.")
        if not files:
            if library_name is None:
                raise ValueError(f"Found no file named '{fstr!s}'")

            raise ValueError(f"Found no file named '{fstr!s}' in library '{library_name!s}'")
        return files[0]

    def get_source_files(
        self,
        pattern="*",
        library_name: Optional[str] = None,
        allow_empty: Optional[bool] = False,
    ):
        """
        Get a list of source files

        :param pattern: A wildcard pattern matching either an absolute or relative path
        :param library_name: The name of a specific library to search if not all libraries
        :param allow_empty: To disable an error if no files matched the pattern
        :returns: A :class:`.SourceFileList` object
        """
        results = []
        for source_file in self._project.get_source_files_in_order():
            if library_name is not None:
                if source_file.library.name != library_name:
                    continue

            if not (
                fnmatch(str(Path(source_file.name).resolve()), pattern)
                or fnmatch(ostools.simplify_path(source_file.name), pattern)
            ):
                continue

            results.append(SourceFile(source_file, self._project, self))

        check_not_empty(
            results,
            allow_empty,
            f"Pattern {pattern!r} did not match any file"
            + (f"within library {library_name!s}" if library_name is not None else ""),
        )

        return SourceFileList(results)

    def add_source_files(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        pattern,
        library_name: str,
        preprocessors=None,
        include_dirs=None,
        defines=None,
        allow_empty: Optional[bool] = False,
        vhdl_standard: Optional[str] = None,
        no_parse: Optional[bool] = False,
        file_type=None,
    ):
        """
        Add source files matching wildcard pattern to library

        :param pattern: A wildcard pattern matching the files to add or a list of files
        :param library_name: The name of the library to add files into
        :param include_dirs: A list of include directories
        :param defines: A dictionary containing Verilog defines to be set
        :param allow_empty: To disable an error if no files matched the pattern
        :param vhdl_standard: The VHDL standard used to compile files,
                              if None VUNIT_VHDL_STANDARD environment variable is used
        :param no_parse: Do not parse file(s) for dependency or test scanning purposes
        :param file_type: The type of the file; ``"vhdl"``, ``"verilog"``  or ``"systemverilog"``.
                          Auto-detected by default when set to ``None``.
        :returns: A list of files (:class:`.SourceFileList`) which were added

        :example:

        .. code-block:: python

           prj.add_source_files("*.vhd", "lib")

        """
        return self.library(library_name).add_source_files(
            pattern=pattern,
            preprocessors=preprocessors,
            include_dirs=include_dirs,
            defines=defines,
            allow_empty=allow_empty,
            vhdl_standard=vhdl_standard,
            no_parse=no_parse,
            file_type=file_type,
        )

    def add_source_file(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        file_name: Union[str, Path],
        library_name: str,
        preprocessors=None,
        include_dirs=None,
        defines=None,
        vhdl_standard: Optional[str] = None,
        no_parse: Optional[bool] = False,
        file_type=None,
    ):
        """
        Add source file to library

        :param file_name: The name of the file
        :param library_name: The name of the library to add the file into
        :param include_dirs: A list of include directories
        :param defines: A dictionary containing Verilog defines to be set
        :param vhdl_standard: The VHDL standard used to compile this file,
                              if None VUNIT_VHDL_STANDARD environment variable is used
        :param no_parse: Do not parse file for dependency or test scanning purposes
        :param file_type: The type of the file; ``"vhdl"``, ``"verilog"``  or ``"systemverilog"``.
                          Auto-detected by default when set to ``None``.
        :returns: The :class:`.SourceFile` which was added

        :example:

        .. code-block:: python

           prj.add_source_file("file.vhd", "lib")

        """
        return self.library(library_name).add_source_file(
            file_name=str(file_name),
            preprocessors=preprocessors,
            include_dirs=include_dirs,
            defines=defines,
            vhdl_standard=vhdl_standard,
            no_parse=no_parse,
            file_type=file_type,
        )

    def _preprocess(self, library_name: str, file_name: Union[str, Path], preprocessors):
        """
        Preprocess file_name within library_name using explicit preprocessors
        if preprocessors is None then use implicit globally defined preprocessors.
        """
        # @TODO dependency checking etc...

        if preprocessors is None:
            preprocessors = self._preprocessors

        fstr = str(file_name)

        if not preprocessors:
            return fstr

        preprocessors.sort(key=lambda x: 0 if not hasattr(x, "order") else x.order)

        fname = str(Path(file_name).name)

        try:
            code = ostools.read_file(file_name, encoding=HDL_FILE_ENCODING)
            for preprocessor in preprocessors:
                code = preprocessor.run(code, fname)
        except KeyboardInterrupt as exk:
            raise KeyboardInterrupt from exk
        except:  # pylint: disable=bare-except
            traceback.print_exc()
            LOGGER.error("Failed to preprocess %s", fstr)
            return fstr
        else:
            pp_file_name = str(Path(self._preprocessed_path) / library_name / fname)

            idx = 1
            while ostools.file_exists(pp_file_name):
                LOGGER.debug("Preprocessed file exists '%s', adding prefix", pp_file_name)
                pp_file_name = str(
                    Path(self._preprocessed_path) / library_name / f"{idx}_{fname!s}",
                )
                idx += 1

            ostools.write_file(pp_file_name, code, encoding=HDL_FILE_ENCODING)
            return pp_file_name

    def add_preprocessor(self, preprocessor):
        """
        Adds a custom preprocessor to be used on all files. Must be called before adding any files.

        :param preprocessor: Instance of of :class:`.Preprocessor`
        """
        self._preprocessors.append((preprocessor))

    def enable_location_preprocessing(self, additional_subprograms=None, exclude_subprograms=None, order=100):
        """
        Inserts file name and line number information into VUnit check and log subprograms calls. Custom
        subprograms can also be added. Must be called before adding any files.

        :param additional_subprograms: List of custom subprograms to add the line_num and file_name parameters to.
        :param exclude_subprograms: List of VUnit subprograms to exclude from location preprocessing. Used to \
avoid location preprocessing of other functions sharing name with a VUnit log or check subprogram.
        :param order: Integer controlling in which order the location preprocessor is applied in relation to \
other preprocessors. Lowest value first. The order between preprocessors with the same value is undefined.

        :example:

        .. code-block:: python

           prj.enable_location_preprocessing(additional_subprograms=['my_check'],
                                             exclude_subprograms=['log'])

        """
        preprocessor = LocationPreprocessor(order)
        if additional_subprograms is not None:
            for subprogram in additional_subprograms:
                preprocessor.add_subprogram(subprogram)

        if exclude_subprograms is not None:
            for subprogram in exclude_subprograms:
                preprocessor.remove_subprogram(subprogram)

        self.add_preprocessor(preprocessor)

    def enable_check_preprocessing(self, order=200):
        """
        Inserts error context information into VUnit check_relation calls.

        :param order: Integer controlling in which order the check preprocessor is applied in relation to \
other preprocessors. Lowest value first. The order between preprocessors with the same value is undefined.

        """
        self.add_preprocessor(CheckPreprocessor(order))

    def main(self, post_run=None):
        """
        Run vunit main function and exit

        :param post_run: A callback function which is called after
          running tests. The function must accept a single `results`
          argument which is an instance of :class:`.Results`
        """
        try:
            all_ok = self._main(post_run)
        except KeyboardInterrupt:
            sys.exit(1)
        except CompileError:
            sys.exit(1)
        except SystemExit:
            sys.exit(1)
        except:  # pylint: disable=bare-except
            if self._args.dont_catch_exceptions:
                raise
            traceback.print_exc()
            sys.exit(1)

        if (not all_ok) and (not self._args.exit_0):
            sys.exit(1)

        sys.exit(0)

    def _create_tests(self, simulator_if: Union[None, SimulatorInterface]):
        """
        Create the test cases
        """
        self._test_bench_list.warn_when_empty()
        test_list = self._test_bench_list.create_tests(simulator_if, self._args.seed, self._args.elaborate)
        test_list.keep_matches(self._test_filter)
        return test_list

    def _main(self, post_run):
        """
        Base vunit main function without performing exit
        """
        if self._include_in_test_pattern or self._exclude_from_test_pattern:
            self._update_test_filter(self._include_in_test_pattern, self._exclude_from_test_pattern)

        if self._args.export_json is not None:
            return self._main_export_json(self._args.export_json)

        if self._args.list:
            return self._main_list_only()

        if self._args.files:
            return self._main_list_files_only()

        if self._args.compile:
            return self._main_compile_only()

        all_ok = self._main_run(post_run)
        return all_ok

    def _update_test_filter(self, include_dependencies=None, exclude_dependencies=None):
        """
        Update test filter to reflect included and excluded testbenches
        """
        # Default is to include all files and exclude none
        include_dependencies = "*" if include_dependencies is None else include_dependencies

        project = self._project
        project_source_files = project.get_source_files_in_order()
        self._dependency_graph = project.create_dependency_graph(True)

        def get_dependent_files(dependencies):
            "Return all project files dependent on project files matching any of the dependencies."
            if not dependencies:
                return set()

            # Get project files matching any pattern
            dependency_files = set()
            for source_file in project_source_files:
                for dependency in dependencies:
                    dependency_str = str(dependency) if isinstance(dependency, Path) else dependency
                    dependency_str = os.path.normpath(dependency_str)
                    if source_file.original_name.match(dependency_str):
                        dependency_files.add(source_file)
                    # This covers the case where the dependency is a relative path starting with ../
                    elif source_file.original_name.match(os.path.abspath(dependency_str)):
                        dependency_files.add(source_file)

            # Get dependent files, non-testbench files included
            dependent_files = set(project.get_affected_files(dependency_files, self._dependency_graph.get_dependent))

            return dependent_files

        dependent_files = get_dependent_files(include_dependencies) - get_dependent_files(exclude_dependencies)

        # Extract testbenches from dependent files
        dependent_testbenches = []
        for testbench in self._test_bench_list.get_test_benches():
            if testbench.design_unit.source_file in dependent_files:
                dependent_testbenches.append(testbench)

        # Create test patterns for remaining testbenches: lib_name.tb_name*
        test_patterns = [f"{testbench.library_name}.{testbench.name}*" for testbench in dependent_testbenches]

        # Update test filter to match test patterns
        if isinstance(self._args.test_patterns, list):
            test_patterns += self._args.test_patterns

        self._test_filter = self._make_test_filter(  # pylint: disable=attribute-defined-outside-init
            self._args, test_patterns
        )

    def _create_simulator_if(self):
        """
        Create new simulator instance
        """

        if self._simulator_class is None:
            LOGGER.error(
                "No available simulator detected.\n"
                "Simulator binary folder must be available in PATH environment variable.\n"
                "Simulator binary folder can also be set the in VUNIT_<SIMULATOR_NAME>_PATH environment variable.\n"
            )
            sys.exit(1)

        if not Path(self._simulator_output_path).exists():
            os.makedirs(self._simulator_output_path)

        simulator_if = self._simulator_class.from_args(args=self._args, output_path=self._simulator_output_path)
        simulator_if.simulator_hooks = self._simulator_hooks
        return simulator_if

    def _get_test_history(self, simulator_if):
        """
        Return test history from database after removing history for removed tests.
        """
        key = b"test_history"
        if key not in self._database:
            return {}

        test_history = self._database[key]

        # Prune removed tests from history
        full_test_list = self._test_bench_list.create_tests(simulator_if, self._args.seed, self._args.elaborate)
        full_test_list = {test_suite.name: test_suite for test_suite in full_test_list}

        pruned_test_history = {
            test_suite_name: test_suite_data
            for test_suite_name, test_suite_data in test_history.items()
            if test_suite_name in full_test_list
        }
        for test_suite_name, test_suite_data in pruned_test_history.items():
            pruned_test_suite_data = {
                test_name: test_data
                for test_name, test_data in test_suite_data.items()
                if test_name in full_test_list[test_suite_name].test_names
            }
            pruned_test_history[test_suite_name] = pruned_test_suite_data

        return pruned_test_history

    def _get_latest_dependency_updates(self):
        """
        Return the timestamp for the latest updated dependency of each file.
        """
        if not self._dependency_graph:
            self._dependency_graph = self._project.create_dependency_graph(True)

        source_files_in_order = self._dependency_graph.toposort()
        source_file_timestamps = self._project.get_compile_timestamps(source_files_in_order)
        for source_file in source_files_in_order:
            hash_file_name = self._project.hash_file_name_of(source_file)
            if not ostools.file_exists(hash_file_name) or (
                ostools.read_file(hash_file_name) != source_file.content_hash
            ):
                source_file_timestamps[source_file] = 10e9

        for source_file, timestamp in source_file_timestamps.items():
            dependency_time_stamps = [
                source_file_timestamps[dependency]
                for dependency in self._dependency_graph.get_direct_dependencies(source_file)
                if source_file_timestamps[dependency] is not None
            ]

            if timestamp is not None:
                dependency_time_stamps.append(timestamp)

            if dependency_time_stamps:
                source_file_timestamps[source_file] = max(dependency_time_stamps)
            else:
                source_file_timestamps[source_file] = None

        return {source_file.name: timestamp for source_file, timestamp in source_file_timestamps.items()}

    def export_items(self, keys: Iterable[str], directory_path: Union[str, Path]):
        """
        Export items.

        :param keys : List or other iterable of strings denoting the items to be exported. Valid keys are:
                    * test_history - Exports the test history on which optimized test prioritization is based. The
                                     exported test history can be imported to a clean project, such as a CI pipeline,
                                     with :meth:`.import_items`.

        :param directory_path: Path to the directory dedicated to the items. The directory is created if it doesn't
                               already exists **and is cleared of all contents** if it already exists.
        """
        database_path = str(Path(directory_path))
        database = DataBase(database_path, new=True)
        pickled_database = PickledDataBase(database)
        pickled_database[b"version"] = self._pickled_database_version
        valid_keys = ["test_history"]
        for key in keys:
            if key not in valid_keys:
                raise RuntimeError(f"{key} is not a valid key")
            pickled_database[key.encode()] = self._database[key.encode()]

    def import_items(self, directory_path: Union[str, Path]):
        """
        Import previously exported items, see :meth:`.export_items`.

        :param directory_path: Path to the directory containing the items.
        """
        database_path = str(Path(directory_path))
        if not database_path:
            raise RuntimeError(f"Failed to find {database_path}")

        try:
            database = DataBase(database_path)
        except KeyboardInterrupt as exk:
            raise KeyboardInterrupt from exk
        except:  # pylint: disable=bare-except
            traceback.print_exc()
            raise

        pickled_database = PickledDataBase(database)

        if b"version" not in pickled_database:
            raise RuntimeError("Failed to find version of database.")

        database_version = pickled_database[b"version"]

        if database_version[0] != self._pickled_database_version[0]:
            raise RuntimeError(
                f"Database version mismatch. Got version {database_version[0]}, "
                f"expected version {self._pickled_database_version[0]}."
            )

        if database_version[1] > self._pickled_database_version[1]:
            raise RuntimeError(
                f"Database pickle protocol mismatch. Got pickle protocol {database_version[1]}, "
                f"expected pickle protocol <= {self._pickled_database_version[1]}."
            )

        for key in pickled_database:
            if key == b"version":
                continue

            self._database[key] = pickled_database[key]

    def _update_test_history(self, report, simulator_if):
        """
        Update the database test history with the results from the completed test run.
        """
        test_suite_data = {}
        for test_result in report:
            if test_result.test_suite_name not in test_suite_data:
                test_suite_data[test_result.test_suite_name] = {}

            if test_result.name not in test_suite_data[test_result.test_suite_name]:
                test_suite_data[test_result.test_suite_name][test_result.name] = {}

            test_suite_data[test_result.test_suite_name][test_result.name]["total_time"] = test_result.time
            test_suite_data[test_result.test_suite_name][test_result.name]["passed"] = test_result.passed
            test_suite_data[test_result.test_suite_name][test_result.name]["skipped"] = test_result.skipped
            test_suite_data[test_result.test_suite_name][test_result.name]["failed"] = test_result.failed
            test_suite_data[test_result.test_suite_name][test_result.name]["start_time"] = test_result.start_time
            test_suite_data[test_result.test_suite_name][test_result.name]["seed"] = test_result.seed

        test_history = self._get_test_history(simulator_if)

        for test_suite_name, data in test_suite_data.items():
            if test_suite_name not in test_history:
                test_history[test_suite_name] = {}

            test_history[test_suite_name].update(data)

        self._database[b"test_history"] = test_history

    def _get_test_list_depending_on_change(self, test_list):
        """
        Extract the test suites in test_list that depends on changes.
        """
        if self._latest_dependency_updates is None:
            self._latest_dependency_updates = self._get_latest_dependency_updates()

        if self._test_history is None:
            self._test_history = self._get_test_history(simulator_if=None)

        def depending_on_change(test_suite):
            latest_dependency_update = self._latest_dependency_updates[test_suite.file_name]
            test_suite_history = self._test_history.get(test_suite.name, None)
            if test_suite_history:
                test_start_times = [test_data["start_time"] for test_data in test_suite_history.values()]
                if None in test_start_times:
                    return True

                return min(test_start_times) < latest_dependency_update

            return True

        new_test_list = TestList()
        for test_suite in test_list:
            if depending_on_change(test_suite):
                new_test_list.add_suite(test_suite)

        return new_test_list

    def _main_run(self, post_run):
        """
        Main with running tests
        """
        simulator_if = self._create_simulator_if()
        test_list = self._create_tests(simulator_if)
        if self._args.changed:
            test_list = self._get_test_list_depending_on_change(test_list)

        if self._args.minimal and test_list.num_tests == 0:
            LOGGER.warning("Test list is empty. Skipping compilation.")
        else:
            self._compile(simulator_if)
            print()

        start_time = ostools.get_time()
        report = TestReport(printer=self._printer)

        try:
            self._run_test(test_list, report, simulator_if)
        except KeyboardInterrupt:
            print()
            LOGGER.debug("_main: Caught Ctrl-C shutting down")
        finally:
            del test_list

        report.set_real_total_time(ostools.get_time() - start_time)
        self._update_test_history(report, simulator_if)
        report.print_str()

        if post_run is not None:
            post_run(results=Results(self._output_path, simulator_if, report))

        del simulator_if

        if self._args.xunit_xml is not None:
            xml = report.to_junit_xml_str(self._args.xunit_xml_format)
            ostools.write_file(self._args.xunit_xml, xml)

        return report.all_ok()

    def _main_list_only(self):
        """
        Main function when only listing test cases
        """
        test_list = self._create_tests(simulator_if=None)
        if self._args.changed:
            test_list = self._get_test_list_depending_on_change(test_list)

        for test_name in test_list.test_names:
            print(test_name)
        print(f"Listed {test_list.num_tests} tests")
        return True

    def _main_export_json(self, json_file_name: Union[str, Path]):  # pylint: disable=too-many-locals
        """
        Main function when exporting to JSON
        """

        file_objects = self.get_compile_order()
        files = []
        for source_file in file_objects:
            files.append(
                {
                    "file_name": str(Path(source_file.name).resolve()),
                    "library_name": source_file.library.name,
                }
            )

        tests = []
        for test_suite in self._create_tests(simulator_if=None):
            test_information = test_suite.test_information
            test_configuration = test_suite.test_configuration
            for name in test_suite.test_names:
                info = test_information[name]
                config = test_configuration[name]

                attributes = {}
                for attr in info.attributes:
                    attributes[attr.name] = attr.value

                attributes.update(config.attributes)

                tests.append(
                    {
                        "name": name,
                        "location": {
                            "file_name": str(info.location.file_name),
                            "offset": info.location.offset,
                            "length": info.location.length,
                        },
                        "attributes": attributes,
                    }
                )

        json_data = {
            # The semantic version (https://semver.org/) of the JSON export data format
            "export_format_version": {"major": 1, "minor": 0, "patch": 0},
            # The set of files added to the project
            "files": files,
            # The list of all tests
            "tests": tests,
        }

        with Path(json_file_name).open("w", encoding="utf-8") as fptr:
            json.dump(json_data, fptr, sort_keys=True, indent=4, separators=(",", ": "))

        return True

    def _main_list_files_only(self):
        """
        Main function when only listing files
        """
        files = self.get_compile_order()
        for source_file in files:
            print(f"{source_file.library.name!s}, {source_file.name!s}")
        print(f"Listed {len(files)} files")
        return True

    def _main_compile_only(self):
        """
        Main function when only compiling
        """
        simulator_if = self._create_simulator_if()
        self._compile(simulator_if)
        return True

    def _create_output_path(self, clean: bool):
        """
        Create or re-create the output path if necessary
        """
        if clean:
            ostools.renew_path(self._output_path)
        elif not Path(self._output_path).exists():
            os.makedirs(self._output_path)

        ostools.renew_path(self._preprocessed_path)

    @property
    def vhdl_standard(self) -> str:
        return str(self._vhdl_standard)

    @property
    def _preprocessed_path(self):
        return str(Path(self._output_path) / "preprocessed")

    @property
    def codecs_path(self):
        return str(Path(self._output_path) / "codecs")

    def _compile(self, simulator_if: SimulatorInterface):
        """
        Compile entire project
        """
        # get test benches
        if self._args.minimal:
            target_files = self._get_testbench_files(simulator_if)
        else:
            target_files = None

        simulator_if.compile_project(
            self._project,
            continue_on_error=self._args.keep_compiling,
            printer=self._printer,
            target_files=target_files,
        )

    def _get_testbench_files(self, simulator_if: Union[None, SimulatorInterface]):
        """
        Return the list of all test bench files for the currently selected tests to run
        """
        test_list = self._create_tests(simulator_if)
        tb_file_names = {test_suite.file_name for test_suite in test_list}
        return [
            self.get_source_file(file_name)._source_file  # pylint: disable=protected-access
            for file_name in tb_file_names
        ]

    def _run_test(self, test_cases, report, simulator_if):
        """
        Run the test suites and return the report
        """

        if self._args.verbose:
            verbosity = TestRunner.VERBOSITY_VERBOSE
        elif self._args.quiet:
            verbosity = TestRunner.VERBOSITY_QUIET
        else:
            verbosity = TestRunner.VERBOSITY_NORMAL

        # Ordered test priority can be achieved by not supplying
        # any history. When no history is supplied, the latest dependency
        # updates serves no purpose and need not to be calculated.
        if self._args.test_prio == "ordered":
            latest_dependency_updates = {}
            test_history = {}
        else:
            latest_dependency_updates = self._get_latest_dependency_updates()
            test_history = self._get_test_history(simulator_if)

        runner = TestRunner(
            report,
            str(Path(self._output_path) / TEST_OUTPUT_PATH),
            self._run_script_path,
            verbosity=verbosity,
            num_threads=self._args.num_threads,
            fail_fast=self._args.fail_fast,
            dont_catch_exceptions=self._args.dont_catch_exceptions,
            no_color=self._args.no_color,
            latest_dependency_updates=latest_dependency_updates,
            test_history=test_history,
        )
        runner.run(test_cases)

    def add_verilog_builtins(self):
        """
        Add VUnit Verilog builtin libraries.

        .. IMPORTANT::
          As of VUnit v5, class ``vunit.verilog`` is removed.
          Verilog users need to call this method explicitly in order to preserve the functionality.
          See :vunit_issue:`777`.
        """
        self._builtins.add_verilog_builtins()

    def add_vhdl_builtins(self, external=None, use_external_log=None):
        """
        Add VUnit VHDL builtin libraries.

        :param external: struct to provide bridges for the external VHDL API.
        :param use_external_log: path to external implementation of common_log_pkg-body to allow
            VUnit log messages to be redirected to another logging framework.

        :example:

        .. code-block:: python

            VU.add_vhdl_builtins(external={
                'string': ['path/to/custom/file'],
                'integer': ['path/to/custom/file']}
            )

        .. IMPORTANT::
          As of VUnit v5, option ``compile_builtins`` of methods :meth:`from_argv` and :meth:`from_args` is removed.
          VHDL users need to call this method explicitly in order to preserve the functionality.
          See :vunit_issue:`777`.
        """
        self._builtins.add_vhdl_builtins(external=external, use_external_log=use_external_log)

    def add_package(self, package_name: str, allow_setup: bool = False) -> None:
        """
        Add a VUnit package, that is an installed Python package providing HDL code.

        See :ref:`vunit_packages` for how a package is created.

        :param package_name: The name of the Python package. Dashes and dots are, just like for
                             PyPI package names, equivalent to underscores.
        :param allow_setup: Allow the setup function of the package to run. Defaults to ``False``,
                            which makes a package declaring a setup function an error such that no
                            Python code of a package runs unless the run script asks for it.

        :example:

        .. code-block:: python

            VU.add_package("vunit-json-for-vhdl")
        """

        add_vunit_package(self, package_name, allow_setup=allow_setup)

    def add_com(self):
        """
        Add communication package
        """
        self._builtins.add("com")

    def add_array_util(self):
        """
        Add array util
        """
        self._builtins.add("array_util")

    def add_random(self):
        """
        Add random
        """
        self._builtins.add("random")

    def add_verification_components(self):
        """
        Add verification component library
        """
        self._builtins.add("verification_components")

    def add_osvvm(self):
        """
        Removed osvvm library
        """
        raise RuntimeError("""\
add_osvvm() has been removed. OSVVM support is now provided through a separate package.

Install it with:

pip install vunit-osvvm

Then replace the add_osvvm() call with add_package("vunit-osvvm").
""")

    def add_json4vhdl(self):
        """
        Removed json4vhdl add-on.
        """
        raise RuntimeError("""\
add_json4vhdl() has been removed. JSON-for-VHDL support is now provided through a separate package.

Install it with:

pip install vunit-json-for-vhdl

Then replace the add_json4vhdl() call with add_package("vunit-json-for-vhdl").
""")

    def update_test_pattern(
        self,
        include_dependent_on: Optional[Iterable[Union[str, Path]]] = None,
        exclude_dependent_on: Optional[Iterable[Union[str, Path]]] = None,
    ) -> None:
        """
        Update test pattern to include testbenches depending on source files with a file path matching any of the
        patterns given in `include_dependent_on_file_patterns` but exclude testbenches depending on source file
        patterns in `exclude_dependent_on_file_patterns`.

        Excluded testbenches take precedence over included testbenches. Test patterns given on the command line take
        precedence over excluded testbenches.

        :param include_dependent_on: List or other iterable of :class:`str` or :class:`pathlib.Path` items,
                                     each representing a relative, an absolute file path
                                     pattern. Applied recursively. Default is including
                                     all project source files.
        :param exclude_dependent_on: List or other iterable of :class:`str` or :class:`pathlib.Path` items,
                                     each representing a relative or an absolute file path
                                     pattern. Applied recursively. Default is excluding no
                                     project source file.
        :returns: None
        """
        self._include_in_test_pattern = include_dependent_on
        self._exclude_from_test_pattern = exclude_dependent_on

    def get_compile_order(self, source_files=None):
        """
        Get the compile order of all or specific source files and
        their dependencies.

        A dependency of file **A** in terms of compile order is any
        file **B** which **must** be successfully compiled before **A**
        can be successfully compiled.

        This is **not** the same as all files required to successfully elaborate **A**.
        For example using component instantiation in VHDL there is no
        compile order dependency but the component instance will not
        elaborate if there is no binding component.

        :param source_files: A list of :class:`.SourceFile` objects or `None` meaning all
        :returns: A list of :class:`.SourceFile` objects in compile order.
        """
        if source_files is None:
            source_files = self.get_source_files(allow_empty=True)

        target_files = [source_file._source_file for source_file in source_files]  # pylint: disable=protected-access
        source_files = self._project.get_dependencies_in_compile_order(target_files)
        return SourceFileList([SourceFile(source_file, self._project, self) for source_file in source_files])

    def get_implementation_subset(self, source_files):
        """
        Get the subset of files which are required to successfully
        elaborate the list of input files without any missing
        dependencies.

        :param source_files: A list of :class:`.SourceFile` objects
        :returns: A list of :class:`.SourceFile` objects which is the implementation subset.
        """
        target_files = [source_file._source_file for source_file in source_files]  # pylint: disable=protected-access
        source_files = self._project.get_dependencies_in_compile_order(target_files, implementation_dependencies=True)
        return SourceFileList([SourceFile(source_file, self._project, self) for source_file in source_files])

    def get_simulator_name(self):
        """
        Get the name of the simulator used.

        Will return None if no simulator was found.
        """
        if self._simulator_class is None:
            return None
        return self._simulator_class.name

    def simulator_supports_coverage(self):
        """
        Returns True when the simulator supports coverage

        Will return None if no simulator was found.
        """
        if self._simulator_class is None:
            return None
        return self._simulator_class.supports_coverage()
