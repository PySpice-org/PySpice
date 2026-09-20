####################################################################################################
#
# PySpice - A Spice Package for Python
# Copyright (C) 2014 Fabrice Salvaire
# SPDX-License-Identifier: AGPL-3.0-or-later
#
####################################################################################################

"""This module provides a Python interface to the Ngspice shared library described in the *ngspice
as shared library or dynamic link library* section of the Ngspice user manual.

In comparison to the subprocess interface, it provides an interaction with the simulator through
commands and callbacks and it enables the usage of external voltage and current source in the
circuit.

.. This approach corresponds to the *standard way* to make an interface to a simulator code.

.. warning:: Since we don't simulate a circuit in a fresh environment on demand, this approach is
 less safe than the subprocess approach. In case of bugs within Ngspice, we can expect some side
 effects like memory leaks or worse unexpected things.

This interface use the CFFI module to interface with the shared library. It is thus suited to run
within the Pypy interpreter which implements JIT optimisation for Python.

It can also be used to experiment parallel simulation as explained in the Ngspice user manual. But
it seems the Ngspice source code was designed with global variables which imply to use one copy of
the shared library by worker as explained in the manual.

.. warning:: This interface can strongly slow down the simulation if the input or output callbacks
  is used.  If the simulation time goes wrong for you then you need to implement the callbacks at a
  lower level than Python. You can have look to Pypy, Cython or a C extension module.

"""

####################################################################################################

# 16.7 Environmental variables
# 16.7.1 Ngspice specific variables
#
# SPICE_LIB_DIR
#   default: /usr/local/share/ngspice (Linux, CYGWIN), C:\Spice\share\ngspice (Windows)
# SPICE_EXEC_DIR
#   default: /usr/local/bin (Linux, CYGWIN), C:\Spice\bin (Windows)
# SPICE_ASCIIRAWFILE
#   default: 0
#   Format of the rawfile. 0 for binary, and 1 for ascii.
# SPICE_SCRIPTS
#   default: $SPICE_LIB_DIR/scripts
#   In this directory the spinit file will be searched.
# NGSPICE_MEAS_PRECISION
#   default: 5
#   Sets the number of digits if output values are printed by the meas(ure) command.
# SPICE_NO_DATASEG_CHECK
#   default: undefined
#   If defined, will suppress memory resource info (probably obsolete, not used on Windows
#   or where the /proc information system is available.)
# NGSPICE_INPUT_DIR
#   default: undefined
#   If defined, using a valid directory name, will add the given directory to the search path
#   when looking for input files (*.cir, *.inc, *.lib).

####################################################################################################

__all__ = [
    'NgSpiceCircuitError',
    'NgSpiceCommandError',
    'NgSpiceShared',
]

####################################################################################################

import ctypes.util
import logging
import os
import platform
import re
from pathlib import Path
from typing import TYPE_CHECKING, Self, cast

import numpy as np
from cffi import FFI

from PySpice.Config import ConfigInstall
from PySpice.Probe.WaveForm import (
    AcAnalysis,
    Analysis,
    DcAnalysis,
    DistortionAnalysis,
    NoiseAnalysis,
    OperatingPoint,
    PoleZeroAnalysis,
    SensitivityAnalysis,
    TransferFunctionAnalysis,
    TransientAnalysis,
    WaveForm,
)
from PySpice.Tools.EnumFactory import EnumFactory
from PySpice.Unit import UnitValueShorcut, u_A, u_Degree, u_F, u_Hz, u_s, u_V

from .SimulationType import SIMULATION_TYPE

if TYPE_CHECKING:
    from ..Netlist import Circuit
    from ..Simulation import Simulation

####################################################################################################

# Fixme: see \n
NEWLINE = os.linesep

ffi = FFI()

_module_logger = logging.getLogger(__name__)

####################################################################################################

class NgSpiceCircuitError(NameError):
    pass

class NgSpiceCommandError(NameError):
    pass

####################################################################################################

def ffi_string_utf8(_) -> str:
    # _ is cdata 'char *'
    _ = ffi.string(_)
    try:
        return _.decode('utf8')
    except UnicodeDecodeError:
        return _

####################################################################################################

class Vector:

    """ This class implements a vector in a simulation output.

    Public Attributes:

      :attr:`data`

      :attr:`name`

    """

    _logger = _module_logger.getChild('Vector')

    ##############################################

    def __init__(
        self,
        ngspice_shared: NgSpiceShared,
        name: str,
        type_: EnumFactory,  # ty: ignore[invalid-type-form]
        data: np.ndarray,
    ) -> None:
        self._ngspice_shared = ngspice_shared
        self._name = str(name)
        self._type = type_
        self._data = data
        self._unit = ngspice_shared.type_to_unit(type_)
        if self._unit is None:
            self._logger.warning(f'Unit is None for {self._name} {self._type}')

    ##############################################

    def __repr__(self) -> str:
        return f'variable: {self._name} {self._type}'

    ##############################################

    @property
    def is_interval_parameter(self) -> bool:
        return self._name.startswith('@')

    ##############################################

    @property
    def is_voltage_node(self) -> bool:
        return self._type == self._ngspice_shared.simulation_type.voltage and not self.is_interval_parameter

    ##############################################

    @property
    def is_branch_current(self) -> bool:
        return self._type == self._ngspice_shared.simulation_type.current and not self.is_interval_parameter

    ##############################################

    @property
    def simplified_name(self) -> str:
        if self.is_voltage_node and self._name.startswith('V('):
            return self._name[2:-1]
        elif self.is_branch_current:
            # return self._name.replace('#branch', '')
            return self._name[:-7]
        else:
            return self._name

    ##############################################

    def to_waveform(
        self,
        abscissa: WaveForm | None = None,
        to_real: bool = False,
        to_float: bool = False,   # Fixme: unused
    ) -> WaveForm:
        """ Return a :obj:`PySpice.Probe.WaveForm` instance. """
        data = self._data
        if to_real:
            data = data.real
        # Fixme: else UnitValue instead of UnitValues
        # if to_float:
        #     data = float(data[0])
        # Note: This is where we convert ndarray to WaveForm object
        if self._unit is not None:
            return WaveForm.from_unit_values(self.simplified_name, self._unit(data), abscissa=abscissa)
        else:
            # Fixme: should happen ? cf. infra warning
            return WaveForm.from_array(self.simplified_name, data, abscissa=abscissa)

####################################################################################################

class Plot(dict):

    """ This class implements a plot in a simulation output.

    Public Attributes:

      :attr:`plot_name`

    """

    ##############################################

    def __init__(self, simulation: Simulation, plot_name: str) -> None:
        super().__init__()
        self._simulation = simulation
        self.plot_name = plot_name

    ##############################################

    @property
    def simulation(self) -> Simulation:
        return self._simulation

    ##############################################

    def nodes(self, to_float: bool = False, abscissa: WaveForm | None = None) -> list[WaveForm]:
        return [variable.to_waveform(abscissa, to_float=to_float)
                for variable in self.values()
                if variable.is_voltage_node]

    ##############################################

    def branches(self, to_float: bool = False, abscissa: WaveForm | None = None) -> list[WaveForm]:
        return [variable.to_waveform(abscissa, to_float=to_float)
                for variable in self.values()
                if variable.is_branch_current]

    ##############################################

    def internal_parameters(self, to_float: bool = False, abscissa: WaveForm | None = None) -> list[WaveForm]:
        return [variable.to_waveform(abscissa, to_float=to_float)
                for variable in self.values()
                if variable.is_interval_parameter]

    ##############################################

    def elements(self, abscissa: WaveForm | None = None) -> list[WaveForm]:
        return [variable.to_waveform(abscissa, to_float=True)
                for variable in self.values()]

    ##############################################

    def to_analysis(self) -> Analysis:
        if self.plot_name.startswith('op'):
            return self._to_operating_point_analysis()
        elif self.plot_name.startswith('sens'):
            return self._to_sensitivity_analysis()
        elif self.plot_name.startswith('dc'):
            return self._to_dc_analysis()
        elif self.plot_name.startswith('ac'):
            return self._to_ac_analysis()
        elif self.plot_name.startswith('tran'):
            return self._to_transient_analysis()
        elif self.plot_name.startswith('disto'):
            return self._to_distortion_analysis()
        elif self.plot_name.startswith('noise'):
            return self._to_noise_analysis()
        elif self.plot_name.startswith('pz'):
            return self._to_polezero_analysis()
        elif self.plot_name.startswith('tf'):
            return self._to_transfer_function_analysis()
        else:
            raise NotImplementedError(f"Unsupported plot name {self.plot_name}")

    ##############################################

    def _to_operating_point_analysis(self) -> OperatingPoint:
        return OperatingPoint(
            simulation=self._simulation,
            nodes=self.nodes(to_float=True),
            branches=self.branches(to_float=True),
            internal_parameters=self.internal_parameters(),
        )

    ##############################################

    def _to_sensitivity_analysis(self) -> SensitivityAnalysis:
        # Fixme: separate v(vinput), analysis.R2.m
        return SensitivityAnalysis(
            simulation=self._simulation,
            elements=self.elements(),  # Fixme: internal parameters ???
            internal_parameters=self.internal_parameters(),
        )

    ##############################################

    def _to_dc_analysis(self) -> DcAnalysis:
        for name in ('v-sweep', 'i-sweep', 'temp-sweep'):
            if name in self:
                sweep_variable = self[name]
                break
        else:
            raise NotImplementedError(str(self))
        sweep = sweep_variable.to_waveform()
        return DcAnalysis(
            simulation=self._simulation,
            sweep=sweep,
            nodes=self.nodes(),
            branches=self.branches(),
            internal_parameters=self.internal_parameters(),
        )

    ##############################################

    def _to_ac_analysis(self) -> AcAnalysis:
        frequency = self['frequency'].to_waveform(to_real=True)
        return AcAnalysis(
            simulation=self._simulation,
            frequency=frequency,
            nodes=self.nodes(),
            branches=self.branches(),
            internal_parameters=self.internal_parameters(),
        )

    ##############################################

    def _to_transient_analysis(self) -> TransientAnalysis:
        time = self['time'].to_waveform(to_real=True)
        return TransientAnalysis(
            simulation=self._simulation,
            time=time,
            nodes=self.nodes(abscissa=time),
            branches=self.branches(abscissa=time),
            internal_parameters=self.internal_parameters(abscissa=time),
        )

    ##############################################

    def _to_polezero_analysis(self) -> PoleZeroAnalysis:
        return PoleZeroAnalysis(
            simulation=self._simulation,
            nodes=self.nodes(),
            branches=self.branches(),
            internal_parameters=self.internal_parameters(),
        )

    ##############################################

    def _to_noise_analysis(self) -> NoiseAnalysis:
        return NoiseAnalysis(
            simulation=self._simulation,
            nodes=self.nodes(),
            branches=self.branches(),
            internal_parameters=self.internal_parameters(),
        )

    ##############################################

    def _to_distortion_analysis(self) -> DistortionAnalysis:
        frequency = self['frequency'].to_waveform(to_real=True)
        return DistortionAnalysis(
            simulation=self._simulation,
            frequency=frequency,
            nodes=self.nodes(),
            branches=self.branches(),
            internal_parameters=self.internal_parameters(),
        )

    ##############################################

    def _to_transfer_function_analysis(self) -> TransferFunctionAnalysis:
        return TransferFunctionAnalysis(
            simulation=self._simulation,
            nodes=self.nodes(),
            branches=self.branches(),
            internal_parameters=self.internal_parameters(),
        )

####################################################################################################

class NgSpiceShared:

    _logger = _module_logger.getChild('NgSpiceShared')

    NGSPICE_PATH: Path = None  # ty: ignore[invalid-assignment]
    LIBRARY_PATH: str = None  # ty: ignore[invalid-assignment]

    MAX_COMMAND_LENGTH = 1023   # Fixme: 1024 ???
    NUMBER_OF_EXEC_CALLS_TO_RELEASE_MEMORY = 10_000

    ##############################################

    @classmethod
    def setup_platform(cls) -> None:
        if ConfigInstall.OS.on_windows and platform.architecture()[0] != '64bit':
            raise NameError('Windows 32bit is no longer supported by NgSpice')

        _ = os.environ.get('NGSPICE_LIBRARY_PATH', None)
        if _ is not None:
            cls.LIBRARY_PATH = _
        else:
            # Fixme: match
            if ConfigInstall.OS.on_windows:
                # Check for MSYSTEM environment first
                msystem = os.environ.get('MSYSTEM')
                mingw_prefix = os.environ.get('MINGW_PREFIX')

                if msystem and mingw_prefix:
                    # Use MINGW paths
                    path = str(Path(mingw_prefix) / 'bin' / 'libngspice-0{}.dll')
                    if 'SPICE_LIB_DIR' not in os.environ:
                        os.environ['SPICE_LIB_DIR'] = str(Path(mingw_prefix) / 'share' / 'ngspice' / 'scripts')
                else:
                    # Fall back to original Windows paths
                    ngspice_path = Path(__file__).parent.joinpath('Spice64_dll')
                    cls.NGSPICE_PATH = ngspice_path
                    # path = ngspice_path.joinpath('dll-vs', 'ngspice-{version}{id}.dll')
                    path = str(ngspice_path.joinpath('dll-vs', 'ngspice{}.dll'))

            elif ConfigInstall.OS.on_osx:
                path = 'libngspice{}.dylib'
            elif ConfigInstall.OS.on_linux:
                path = 'libngspice{}.so'
            else:
                raise NotImplementedError
            cls.LIBRARY_PATH = str(path)

    ##############################################

    @classmethod
    def find_library(cls, name: str) -> str | None:
        # name must not be prefixed by lib !
        if name.startswith('lib'):
            name = name[3:]
        cls._logger.debug(f'Search library "{name}"')
        return ctypes.util.find_library(name)

    ##############################################

    _instances = {}

    @classmethod
    def new_instance(cls, ngspice_id: int = 0, send_data: bool = False, verbose: bool = False) -> Self:
        """Create a NgSpiceShared instance"""
        # Fixme: send_data
        if ngspice_id in cls._instances:
            return cls._instances[ngspice_id]
        else:
            cls._logger.debug(f"New instance for id {ngspice_id}")
            instance = cls(ngspice_id=ngspice_id, send_data=send_data, verbose=verbose)
            cls._instances[ngspice_id] = instance
            return instance

    ##############################################

    def __init__(self, ngspice_id: int = 0, send_data: bool = False, verbose: bool = False) -> None:
        """ Set the *send_data* flag if you want to enable the output callback.

        Set the *ngspice_id* to an integer value if you want to run NgSpice in parallel.
        """
        self._ngspice_id = ngspice_id

        self._spinit_not_found = False

        self._number_of_exec_calls = 0

        self._stdout: list[str] = []
        self._stderr: list[str] = []
        self._error_in_stdout: bool = None  # ty: ignore[invalid-assignment]
        self._error_in_stderr: bool = None  # ty: ignore[invalid-assignment]

        self._has_cider: bool = None  # ty: ignore[invalid-assignment]
        self._has_xspice: bool = None  # ty: ignore[invalid-assignment]
        self._ngspice_version: int = None  # ty: ignore[invalid-assignment]
        self._extensions: list[str] = []

        self._library_path = None
        self._load_library(verbose)
        self._init_ngspice(send_data)

        self._is_running = False

    ##############################################
    @property
    def spinit_not_found(self) -> bool:
        return self._spinit_not_found

    ##############################################

    @property
    def library_path(self) -> str | None:
        if self._library_path is None:
            if self._ngspice_id:  # ruff: ignore[if-else-block-instead-of-if-exp]
                _ = f'{self._ngspice_id}'   # id =
            else:
                _ = ''
            library_path = self.find_library(self.LIBRARY_PATH.format(_))
            self._library_path = library_path
        return self._library_path

    ##############################################

    def _load_library(self, verbose: bool) -> None:
        if ConfigInstall.OS.on_windows and 'SPICE_LIB_DIR' not in os.environ:
            # https://sourceforge.net/p/ngspice/discussion/133842/thread/1cece652/#4e32/5ab8/9027
            # When environment variable SPICE_LIB_DIR is empty, ngspice looks in C:\Spice64\share\ngspice\scripts
            # Else it tries %SPICE_LIB_DIR%\scripts\spinit
            _ = str(Path(self.NGSPICE_PATH).joinpath('share', 'ngspice'))
            os.environ['SPICE_LIB_DIR'] = _
            # self._logger.warning('Set SPICE_LIB_DIR = %s', _)

        # Fixme: not compatible with supra
        # if 'CONDA_PREFIX' in os.environ:
        #     _ = str(Path(os.environ['CONDA_PREFIX']).joinpath('share', 'ngspice'))
        #     os.environ['SPICE_LIB_DIR'] = _
        #     self._logger.warning('Set SPICE_LIB_DIR = %s', _)

        # https://sourceforge.net/p/ngspice/bugs/490
        # ngspice and Kicad do setlocale(LC_NUMERIC, "C");
        if ConfigInstall.OS.on_windows:
            self._logger.debug('locale LC_NUMERIC is not forced to C')
        elif ConfigInstall.OS.on_linux or ConfigInstall.OS.on_osx:
            self._logger.debug('Set locale LC_NUMERIC to C')
            import locale
            locale.setlocale(locale.LC_NUMERIC, 'C')

        api_path = Path(__file__).parent.joinpath('api.h')
        with open(api_path, encoding='utf8') as fh:
            ffi.cdef(fh.read())

        message = f'Load library {self.library_path}'
        self._logger.debug(message)
        if verbose:
            print(message)
        self._ngspice_shared = ffi.dlopen(self.library_path)

        # Note: cannot yet execute command

    ##############################################

    def _init_ngspice(self, send_data: bool) -> None:
        # Ngspice API: ngSpice_Init ngSpice_Init_Sync
        self._send_char_c = ffi.callback('int (char *, int, void *)', self._send_char)
        self._send_stat_c = ffi.callback('int (char *, int, void *)', self._send_stat)
        self._exit_c = ffi.callback('int (int, bool, bool, int, void *)', self._exit)
        self._send_init_data_c = ffi.callback('int (pvecinfoall, int, void *)', self._send_init_data)
        self._background_thread_running_c = ffi.callback('int (bool, int, void *)', self._background_thread_running)

        if send_data:
            self._send_data_c = ffi.callback('int (pvecvaluesall, int, int, void *)', self._send_data)
        else:
            self._send_data_c = ffi.NULL

        self._get_vsrc_data_c = ffi.callback('int (double *, double, char *, int, void *)', self._get_vsrc_data)
        self._get_isrc_data_c = ffi.callback('int (double *, double, char *, int, void *)', self._get_isrc_data)

        self_c = ffi.new_handle(self)
        self._self_c = self_c  # To prevent garbage collection

        rc = self._ngspice_shared.ngSpice_Init(self._send_char_c,
                                               self._send_stat_c,
                                               self._exit_c,
                                               self._send_data_c,
                                               self._send_init_data_c,
                                               self._background_thread_running_c,
                                               self_c)
        if rc:
            raise NameError(f"Ngspice_Init returned {rc}")

        ngspice_id_c = ffi.new('int *', self._ngspice_id)
        self._ngspice_id = ngspice_id_c  # To prevent garbage collection
        rc = self._ngspice_shared.ngSpice_Init_Sync(
            self._get_vsrc_data_c,
            self._get_isrc_data_c,
            ffi.NULL,  # GetSyncData
            ngspice_id_c,
            self_c,
        )
        if rc:
            raise NameError(f"Ngspice_Init_Sync returned {rc}")

        self._get_version()

        try:
            self._simulation_type = EnumFactory('SimulationType', SIMULATION_TYPE[self._ngspice_version])
        except KeyError:
            # See SimulationType.py
            self._simulation_type = EnumFactory('SimulationType', SIMULATION_TYPE['last'])
            self._logger.warning(f"Newer Ngspice version that could be unsupported {self._ngspice_version}")
        self._type_to_unit = {
            self._simulation_type.time: u_s,
            self._simulation_type.voltage: u_V,
            self._simulation_type.current: u_A,
            self._simulation_type.frequency: u_Hz,
            self._simulation_type.capacitance: u_F,
            self._simulation_type.temperature: u_Degree,
        }

        # Prevent paging output of commands (hangs)
        self.set('nomoremode')

    ##############################################

    @staticmethod
    def _send_char(message_c, ngspice_id: int, user_data) -> int:
        # message_c is char *
        # user_data us void *
        """Callback for sending output from stdout, stderr to caller"""
        self = ffi.from_handle(user_data)
        _module_logger.debug(str(ffi.string(message_c)))
        message = ffi_string_utf8(message_c)

        # split message in "<prefix><match = ' '><content>"
        prefix, _, content = message.partition(' ')
        if prefix == 'stderr':
            self._stderr.append(content)
            if content.startswith('Using SPARSE'):
                func = self._logger.info
            elif content.startswith('Warning:'):
                func = self._logger.warning
            elif content.startswith('Using'): # Ignore "Using ... as Direct Linear Solver" messages
                func = self._logger.debug
            else:
                self._error_in_stderr = True
                func = self._logger.error
                if content.strip() == "Note: can't find init file.":
                    self._spinit_not_found = True
                    self._logger.warning('spinit was not found')
            func(content)
        else:
            self._stdout.append(content)
            # Fixme: Ngspice writes error on stdout and stderr ...
            if 'error' in content.lower():
                self._error_in_stdout = True
            # if self._error_in_stdout:
            #     self._logger.warning(content)

        # Fixme: ???
        return self.send_char(message, ngspice_id)

    ##############################################

    @staticmethod
    def _send_stat(message, ngspice_id: int, user_data):
        """Callback for simulation status to caller"""
        self = ffi.from_handle(user_data)
        return self.send_stat(ffi_string_utf8(message), ngspice_id)

    ##############################################

    @staticmethod
    def _exit(exit_status, immediate_unloding, quit_exit, ngspice_id: int, user_data):
        """Callback for asking for a reaction after controlled exit"""
        self = ffi.from_handle(user_data)
        self._logger.debug(
            f'ngspice_id-{ngspice_id} exit status={exit_status} immediate_unloding={immediate_unloding}'
            f' quit_exit={quit_exit}'
        )
        return exit_status

    ##############################################

    @staticmethod
    def _send_data(data, number_of_vectors: int, ngspice_id: int, user_data) -> int:
        """Callback to send back actual vector data"""
        self = ffi.from_handle(user_data)
        # self._logger.debug('ngspice_id-{} send_data [{}]'.format(ngspice_id, data.vecindex))
        actual_vector_values = {}
        for i in range(int(number_of_vectors)):
            actual_vector_value = data.vecsa[i]
            vector_name = ffi_string_utf8(actual_vector_value.name)
            value = complex(actual_vector_value.creal, actual_vector_value.cimag)
            actual_vector_values[vector_name] = value
            # self._logger.debug('    Vector: {} {}'.format(vector_name, value))
        return self.send_data(actual_vector_values, number_of_vectors, ngspice_id)

    ##############################################

    @staticmethod
    def _send_init_data(data, ngspice_id: int, user_data):
        """Callback to send back initialization vector data"""
        self = ffi.from_handle(user_data)
        # if self._logger.isEnabledFor(logging.DEBUG):
        #     self._logger.debug('ngspice_id-{} send_init_data'.format(ngspice_id))
        #     number_of_vectors = data.veccount
        #     for i in range(number_of_vectors):
        #         self._logger.debug('  Vector: ' + ffi_string_utf8(data.vecs[i].vecname))
        return self.send_init_data(data, ngspice_id)  # Fixme: should be a Python object

    ##############################################

    @staticmethod
    def _background_thread_running(is_running, ngspice_id: int, user_data) -> None:
        """Callback to indicate if background thread is runnin"""
        self = ffi.from_handle(user_data)
        self._logger.debug(f'ngspice_id-{ngspice_id} background_thread_running {is_running}')
        self._is_running = is_running

    ##############################################

    @staticmethod
    def _get_vsrc_data(voltage, time, node, ngspice_id: int, user_data):
        """FFI Callback"""
        self = ffi.from_handle(user_data)
        return self.get_vsrc_data(voltage, time, ffi_string_utf8(node), ngspice_id)

    ##############################################

    @staticmethod
    def _get_isrc_data(current, time, node, ngspice_id: int, user_data):
        """FFI Callback"""
        self = ffi.from_handle(user_data)
        return self.get_isrc_data(current, time, ffi_string_utf8(node), ngspice_id)

    ##############################################

    def send_char(self, message: str, ngspice_id: int) -> int:
        """ Reimplement this callback in a subclass to process logging messages from the simulator. """
        # self._logger.debug('ngspice-{} send_char {}'.format(ngspice_id, message))
        return 0

    ##############################################

    def send_stat(self, message: str, ngspice_id: int) -> int:
        """ Reimplement this callback in a subclass to process statistic messages from the simulator. """
        # self._logger.debug('ngspice-{} send_stat {}'.format(ngspice_id, message))
        return 0

    ##############################################

    def send_data(self, actual_vector_values, number_of_vectors: int, ngspice_id: int) -> int:
        """ Reimplement this callback in a subclass to process the vector actual values. """
        return 0

    ##############################################

    def send_init_data(self, data, ngspice_id: int) -> int:
        # data is vecinfoall *
        """ Reimplement this callback in a subclass to process the initial data. """
        return 0

    ##############################################

    def get_vsrc_data(self, voltage, time, node, ngspice_id: int) -> int:
        """ Reimplement this callback in a subclass to provide external voltage source. """
        self._logger.debug(f'ngspice_id-{ngspice_id} get_vsrc_data @{time} node {node}')
        return 0

    ##############################################

    def get_isrc_data(self, current, time, node, ngspice_id: int) -> int:
        """ Reimplement this callback in a subclass to provide external current source. """
        self._logger.debug(f'ngspice_id-{ngspice_id} get_isrc_data @{time} node {node}')
        return 0

    ##############################################

    @staticmethod
    def _convert_string_array(array: list) -> list[str]:
        # array is char **
        strings = []
        i = 0
        while True:
            if array[i] == ffi.NULL:
                break
            strings.append(ffi_string_utf8(array[i]))
            i += 1
        return strings

    ##############################################

    @staticmethod
    def _to_python(value: str) -> int | float | str:
        try:
            return int(value)
        except ValueError:
            try:
                # Fixme: return float(value.replace(',', '.'))
                return float(value)
            except ValueError:
                return str(value)

    ##############################################

    @staticmethod
    def _lines_to_dicts(lines: list[str]) -> dict[str, int | float | str]:
        if lines:
            values = {'description': lines[0]}
            values.update({
                parts[0]: NgSpiceShared._to_python(parts[1])
                for parts in map(str.split, lines)
            })
            return values
        else:
            raise ValueError

    ##############################################

    @property
    def is_running(self) -> bool:
        return self._is_running

    ##############################################

    def clear_output(self) -> None:
        self._stdout = []
        self._stderr = []
        self._error_in_stdout = False
        self._error_in_stderr = False

    ##############################################

    @property
    def stdout(self) -> str:
        return os.linesep.join(self._stdout)

    @property
    def stderr(self) -> str:
        return os.linesep.join(self._stderr)

    ##############################################

    def _exec_command(self, command: str, join_lines: bool = True) -> str | list[str]:
        """ Execute a command and return the output. """
        # Ngspice API: ngSpice_Command

        # Prevent memory leaks by periodically freeing ngspice history of past commands
        #   Each command sent to ngspice is stored in the control structures
        if self._number_of_exec_calls > self.NUMBER_OF_EXEC_CALLS_TO_RELEASE_MEMORY:
            # Clear the internal control structures
            self._ngspice_shared.ngSpice_Command(ffi.NULL)
            self._number_of_exec_calls = 0
        self._number_of_exec_calls += 1

        if len(command) > self.MAX_COMMAND_LENGTH:
            raise ValueError(f'Command must not exceed {self.MAX_COMMAND_LENGTH} characters')

        self._logger.debug(f'Execute command: {command}')

        self.clear_output()

        encoded_command = command.encode('ascii')
        rc = self._ngspice_shared.ngSpice_Command(encoded_command)

        if rc:  # Fixme: when not 0 ???
            raise NameError(f"ngSpice_Command '{command}' returned {rc}")

        if self._error_in_stdout or self._error_in_stderr:
            raise NgSpiceCommandError(f"Command '{command}' failed")

        if join_lines:
            return self.stdout
        else:
            return self._stdout

    def exec_command(self, command: str) -> str:
        return cast(str, self._exec_command(command))

    def exec_command_unjoined(self, command: str) -> list[str]:
        return cast(list[str], self._exec_command(command, join_lines=False))

    ##############################################

    def _get_version(self) -> None:
        self._ngspice_version = None  # ty: ignore[invalid-assignment]
        self._has_xspice = False
        self._has_cider = False
        self._extensions = []

        output = self.exec_command('version -f')
        for line in output.split('\n'):
            match = re.match(r'\*\* ngspice\-(\d+)', line)
            if match is not None:
                self._ngspice_version = int(match.group(1))
            # if '** XSPICE extensions included' in line:
            if '** XSPICE' in line:
                self._has_xspice = True
                self._extensions.append('XSPICE')
            # if '** CIDER 1.b1 (CODECS simulator) included' in line:
            if 'CIDER' in line:
                self._has_cider = True
                self._extensions.append('CIDER')

        self._logger.debug(
            'Ngspice version %s with extensions: %s',
            self._ngspice_version,
            ', '.join(self._extensions),
        )

    ##############################################

    @property
    def ngspice_version(self) -> int:
        return self._ngspice_version

    @property
    def has_xspice(self) -> bool:
        """Return True if libngspice was compiled with XSpice support."""
        return self._has_xspice

    @property
    def has_cider(self) -> bool:
        """Return True if libngspice was compiled with CIDER support."""
        return self._has_cider

    ##############################################

    @property
    def simulation_type(self):  # Fixme: Enum
        return self._simulation_type

    def type_to_unit(self, vector_type) -> UnitValueShorcut:  # Fixme:_Enum
        return self._type_to_unit.get(vector_type, None)

    ##############################################

    def _alter(self, command: str, device: str, kwargs) -> None:
        # Performance optimization: dispatch multiple alter commands jointly
        device_name = device.lower()
        commands = []
        commands_str_len = 0
        for key, value in kwargs.items():
            if isinstance(value, (list, tuple)):
                value = '[ ' + ' '.join(value) + ' ]'
            cmd = f'{command} {device_name} {key} = {value}'
            # performance optimization: collect multiple alter commands and
            #                           dispatch them jointly
            commands.append(cmd)
            commands_str_len += len(cmd)
            if commands_str_len + len(commands) > self.MAX_COMMAND_LENGTH:
                self.exec_command(';'.join(commands[:-1]))
                commands = commands[-1:]
                commands_str_len = len(commands[0])
        if commands:
            self.exec_command(';'.join(commands))

    ##############################################

    def alter_device(self, device: str, **kwargs) -> None:
        """Alter device parameters"""
        self._alter('alter', device, kwargs)

    ##############################################

    def alter_model(self, model: str, **kwargs) -> None:
        """Alter model parameters"""
        self._alter('altermod', model, kwargs)

    ##############################################

    def delete(self, debug_number: int) -> None:
        """Remove a trace or breakpoint"""
        self.exec_command(f'delete {debug_number}')

    ##############################################

    def destroy(self, plot_name: str = 'all') -> None:
        """Release the memory holding the output data (the given plot or all plots) for the specified runs."""
        self.exec_command(f'destroy {plot_name}')

    ##############################################

    def device_help(self, device: str) -> str:
        """Shows the user information about the devices available in the simulator. """
        return self.exec_command('devhelp ' + device.lower())

    ##############################################

    def save(self, vector: str) -> None:
        self.exec_command(f'save {vector}')

    ##############################################

    def _show(self, command: str) -> str | dict:
        lines = self.exec_command_unjoined(command)  # , join_lines=False
        if lines:
            values = self._lines_to_dicts(lines)
            return values
        else:
            return ''

    ##############################################

    def show(self, device: str):
        return self._show('show ' + device.lower())

    ##############################################

    def showmod(self, device: str):
        return self._show('showmod ' + device.lower())

    ##############################################

    def source(self, file_path: str) -> None:
        """Read a ngspice input file"""
        self.exec_command('source ' + file_path)

    ##############################################

    def option(self, **kwargs: str) -> None:
        """Set any of the simulator variables."""
        for key, value in kwargs.items():
            self.exec_command(f'option {key} = {value}')

    ##############################################

    def quit(self):
        self.set('noaskquit')
        return self.exec_command('quit')

    ##############################################

    def remove_circuit(self) -> None:
        """Removes the current circuit from the list of circuits sourced into ngspice."""
        self.exec_command('remcirc')

    ##############################################

    def reset(self) -> None:
        """Throw out any intermediate data in the circuit (e.g, after a breakpoint or after one or more
        analyses have been done already), and re-parse the input file. The circuit can then be
        re-run from it’s initial state, overriding the affect of any set or alter commands.

        """
        self.exec_command('reset')

    ##############################################

    def ressource_usage(self, *ressources: str):
        """Print resource usage statistics. If any resources are given, just print the usage of that resource.

        Most resources require that a circuit be loaded. Currently valid resources are:

        * decklineno    Number of lines in deck
        * netloadtime   Nelist loading time
        * netparsetime  Netlist parsing time
        * elapsed       The amount of time elapsed since the last rusage elapsed call.
        * faults        Number of page faults and context switches (BSD only).
        * space         Data space used.
        * time          CPU time used so far.
        * temp          Operating temperature.
        * tnom          Temperature at which device parameters were measured.
        * equations     Circuit Equations
        * time Total    Analysis Time
        * totiter       Total iterations
        * accept        Accepted time-points
        * rejected      Rejected time-points
        * loadtime      Time spent loading the circuit matrix and RHS.
        * reordertime   Matrix reordering time
        * lutime        L-U decomposition time
        * solvetime     Matrix solve time
        * trantime      Transient analysis time
        * tranpoints    Transient time-points
        * traniter      Transient iterations
        * trancuriters  Transient iterations for the last time point*
        * tranlutime    Transient L-U decomposition time
        * transolvetime Transient matrix solve time
        * everything    All of the above.
        """
        if not ressources:
            ressources = ['everything']  # ty: ignore[invalid-assignment]
        command = 'rusage ' + ' '.join(ressources)
        lines = self.exec_command_unjoined(command)  # , join_lines=False
        values = {}
        for line in lines:
            parts = line.split(' = ') if '=' in line else line.split(': ')
            values[parts[0]] = NgSpiceShared._to_python(parts[1])
        return values

    ##############################################

    def set(self, *args: str, **kwargs: str) -> None:
        """Set the value of variables"""
        for key in args:
            self.exec_command(f'set {key}')
        for key, value in kwargs.items():
            self.exec_command(f'option {key} = {value}')

    ##############################################

    def set_circuit(self, name: str) -> None:
        """Change the current circuit"""
        self.exec_command(f'setcirc {name}')

    ##############################################

    def status(self):
        """Display breakpoint information"""
        return self.exec_command('status')

    ##############################################

    def step(self, number_of_steps: int | None = None) -> None:
        """Run a fixed number of time-points"""
        if number_of_steps is None:
            self.exec_command('step')
        else:
            self.exec_command(f'step {number_of_steps}')

    ##############################################

    def stop(self, *args: str, **kwargs: str) -> None:
        """Set a breakpoint.

        Examples::

            ngspice.stop('v(out) > 1', 'v(1) > 10', after=10)

        A when condition can use theses symbols: = <> > < >= <=.

        """
        command = 'stop'
        if 'after' in kwargs:
            command += f' after {kwargs['after']}'
        for condition in args:
            command += f' when {condition}'
        self.exec_command(command)

    ##############################################

    def trace(self, *args: str) -> None:
        """Trace nodes"""
        self.exec_command('trace ' + ' '.join(args))

    ##############################################

    def unset(self, *args: str) -> None:
        """Unset variables"""
        for key in args:
            self.exec_command(f'unset {key}')

    ##############################################

    def where(self):
        """Identify troublesome node or device"""
        return self.exec_command('where')

    ##############################################

    def load_circuit(self, circuit: Circuit) -> None:
        """Load the given circuit string."""
        # Ngspice API: ngSpice_Circ
        circuit_lines = [line for line in str(circuit).splitlines() if line]
        self._logger.debug('ngSpice_Circ\n' + str(circuit))

        # ngspice 33 requires an empty line at the end
        circuit_lines.append("")

        circuit_lines_keepalive = [
            ffi.new("char[]", line.encode('utf8'))
            for line in circuit_lines
        ]
        circuit_lines_keepalive += [ffi.NULL]
        circuit_array = ffi.new("char *[]", circuit_lines_keepalive)
        self.clear_output()
        rc = self._ngspice_shared.ngSpice_Circ(circuit_array)

        if rc:  # Fixme: when not 0 ???
            raise NameError(f"ngSpice_Circ returned {rc}")

        # Fixme: when Ngspice found an error in the circuit, it reports the error in stdout
        # Fixme: https://sourceforge.net/p/ngspice/bugs/496/
        if self._error_in_stdout:
            self._logger.error('\n' + self.stdout)
            raise NgSpiceCircuitError('')

        # for line in circuit_lines:
        #     rc = self._ngspice_shared.ngSpice_Command(('circbyline ' + line).encode('utf8'))
        #     if rc:
        #         raise NameError("ngSpice_Command circbyline returned {}".format(rc))

    ##############################################

    def listing(self):
        command = 'listing'
        return self.exec_command(command)

    ##############################################

    def run(self, background: bool = False) -> None:
        """ Run the simulation. """
        #  in the background thread and wait until the simulation is done
        command = 'bg_run' if background else 'run'
        self.exec_command(command)

        if background:
            self._is_running = True
        else:
            self._logger.debug("Simulation is done")

        # time.sleep(.1) # required before to test if the simulation is running
        # while (self._ngspice_shared.ngSpice_running()):
        #     time.sleep(.1)
        #     self._logger.debug("Simulation is done")

    ##############################################

    def halt(self) -> None:
        """ Halt the simulation in the background thread. """
        self.exec_command('bg_halt')

    ##############################################

    def resume(self, background: bool = True) -> None:
        """ Halt the simulation in the background thread. """
        command = 'bg_resume' if background else 'resume'
        self.exec_command(command)

    ##############################################

    @property
    def plot_names(self):
        """ Return the list of plot names. """
        # Ngspice API: ngSpice_AllPlots
        return self._convert_string_array(self._ngspice_shared.ngSpice_AllPlots())

    ##############################################

    @property
    def last_plot(self):
        """ Return the last plot name. """
        return self.plot_names[0]

    ##############################################

    @staticmethod
    def _flags_to_str(flags):
        # enum dvec_flags {
        #   VF_REAL = (1 << 0),         // The data is real.
        #   VF_COMPLEX = (1 << 1),      // The data is complex.
        #   VF_ACCUM = (1 << 2),        // writedata should save this vector.
        #   VF_PLOT = (1 << 3),         // writedata should incrementally plot it.
        #   VF_PRINT = (1 << 4),        // writedata should print this vector.
        #   VF_MINGIVEN = (1 << 5),     // The v_minsignal value is valid.
        #   VF_MAXGIVEN = (1 << 6),     // The v_maxsignal value is valid.
        #   VF_PERMANENT = (1 << 7)     // Don't garbage collect this vector.
        # };
        if flags & 1:
            return 'real'
        elif flags & 2:
            return 'complex'
        else:
            raise NotImplementedError

    ##############################################

    @staticmethod
    def _vector_is_real(flags: int):
        return flags & 1

    ##############################################

    @staticmethod
    def _vector_is_complex(flags: int):
        return flags & 2

    ##############################################

    def plot(self, simulation: Simulation, plot_name: str) -> Plot:
        """ Return the corresponding plot. """
        # Ngspice API: ngSpice_AllVecs ngGet_Vec_Info

        # plot_name is for example dc with an integer suffix which is increment for each run

        plot = Plot(simulation, plot_name)
        all_vectors_c = self._ngspice_shared.ngSpice_AllVecs(plot_name.encode('utf8'))
        i = 0
        while True:
            if all_vectors_c[i] == ffi.NULL:
                break

            vector_name = ffi_string_utf8(all_vectors_c[i])
            name = '.'.join((plot_name, vector_name))
            vector_info = self._ngspice_shared.ngGet_Vec_Info(name.encode('utf8'))
            # pylint: disable=unsubscriptable-object
            vector_type = self._simulation_type[vector_info.v_type]
            # pylint: enable=unsubscriptable-object
            length = vector_info.v_length
            # template = 'vector[{}] {} type {} flags {} length {}'
            # self._logger.debug(template.format(
            #     i,
            #     vector_name,
            #     vector_type,
            #     self._flags_to_str(vector_info.v_flags),
            #     length,
            # ))
            if vector_info.v_compdata == ffi.NULL:
                # for k in range(length):
                #     print("  [{}] {}".format(k, vector_info.v_realdata[k]))
                tmp_array = np.frombuffer(ffi.buffer(vector_info.v_realdata, length * 8), dtype=np.float64)
                array = np.array(tmp_array, dtype=tmp_array.dtype)  # copy data
                # import json
                # with open(name + '.json', 'w') as fh:
                #     json.dump(list(array), fh)
            else:
                # for k in range(length):
                #     value = vector_info.v_compdata[k]
                #     print(ffi.addressof(value, field='cx_real'), ffi.addressof(value, field='cx_imag'))
                #     print("  [{}] {} + i {}".format(k, value.cx_real, value.cx_imag))
                tmp_array = np.frombuffer(ffi.buffer(vector_info.v_compdata, length * 8 * 2), dtype=np.float64)
                array = np.array(tmp_array[0::2], dtype=np.complex128)
                array.imag = tmp_array[1::2]
            plot[vector_name] = Vector(self, vector_name, vector_type, array)

            i += 1

        return plot

####################################################################################################
#
# Platform setup
#

NgSpiceShared.setup_platform()
