import json
import sys
import math
import time
import threading
import dataclasses
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional
from queue import Queue, Empty
from auto_cycle import AutoCycle
from API.coords import CoordinateSystem

from API.source.ap_interface.io import IO
from io_map import (DI, DO, MACHINE_DI, MACHINE_MB_DI, MACHINE_DO,
                    GRIPPER_DI, GRIPPER_DO,
                    di_active, DIModbus, di_mb_active, MACHINE_DI_SIM, GRIPPER_DI_SIM, SIM_DI)
from config import (POINTS_PATH, TRAJ_PATH, NUM_DIGITAL_IO, GRIPPER_1_DO_INDEX,
                    GRIPPER_2_DO_INDEX, EXECUTION, FINISHED, BLOCK, EXCEPTION,
                    EXEC_TRAJ, GRIPPER_CMD, GRIPPER_1_CMD, GRIPPER_2_CMD,
                    PAUSE_DI_INDEX, IO_POLL_SEC, USE_SIM, LED_POLL_SEC)
from commands import Command, CmdType, RobotTrajectories, RobotPoints
from modbus_manager import ModbusRTUManager, Blinker, ModbusTCPManager
from states_modes_errors import ControllerState, SafetyStatus, MotionMode, LastError
from led_control import LedStateController

sys.path.append("robot-api")
from API.rc_api import RobotApi
from API.source.core.exceptions.data_validation_error.generic_error import (
    FunctionTimeOutError)
from API.source.models.classes.enum_classes.state_classes import (
    InComingControllerState as Ics,
    InComingSafetyStatus as Iss)
from API.source.core.exceptions.data_validation_error.version_error import VersionError


def create_robot_api(robot_ip: str, logger, use_sim: bool = USE_SIM):
    """Создаёт подключение к роботу (или SIM-фасад при ROBOPRO_SIM=1)."""
    if use_sim:
        try:
            from sim.robot_sim import SimRobotApi
        except ImportError:
            logger.error("SIM mode requested but sim.robot_sim is not available")
            return None
        logger.info("SIM mode: using SimRobotApi")
        return SimRobotApi()
    logger.info(f"Connecting to robot at {robot_ip}")
    # AZRP: вместо самостоятельного логгера API используем ветку общего журнала.
    # Настройка родителя robopro выполняется в JournalManager (journal_manager.py).
    # return RobotApi(robot_ip, show_std_traceback=True)
    return RobotApi(
        robot_ip,
        show_std_traceback=True,
        logger=logger.getChild("api"),
    )


@dataclass
class RobotState:
    controller_state: ControllerState = ControllerState(0)
    safety_status: SafetyStatus = SafetyStatus(3)
    tcp_position: List[float] = field(default_factory=lambda: [0.0] * 6)
    joint_position: List[float] = field(default_factory=lambda: [0.0] * 6)
    mode: Optional[MotionMode] = 0
    powered: bool = False
    free_drive: bool = False
    engineer_mode: bool = False
    last_error: Optional[LastError] = 0  # Optional[str] = None
    last_command: Optional[str] = None
    trajectory_state: int = 0
    gripper1_cmd: bool = False
    gripper2_cmd: bool = False
    current_point: int = 0
    gripper1_state: int = 0
    gripper2_state: int = 0
    signals: Dict[str, bool] = field(default_factory=dict)
    outputs: Dict[str, bool] = field(default_factory=dict)
    signals_ts: float = 0.0
    last_message: Optional[str] = None
    cycle_state: str = 'idle'
    m_state: Dict[int, int] = field(default_factory=dict)
    active_machines: Dict[int, bool] = field(
        default_factory=lambda: {1: True, 2: True})
    flags: Dict[str, object] = field(default_factory=dict)
    mb_signals: Dict[str, bool] = field(default_factory=dict)


# state_manager.py
class StateManager:
    """Thread-safe управление состоянием робота"""

    def __init__(self):
        self._lock = threading.Lock()
        self._state = RobotState()

    def update(self, **kwargs):
        """Обновить поля состояния"""
        with self._lock:
            valid_fields = {field_obj.name for field_obj in dataclasses.fields(self._state)}
            for key, value in kwargs.items():
                if key not in valid_fields:
                    raise KeyError(f"Unknown state field: {key}")
                setattr(self._state, key, value)

    def get_snapshot(self) -> RobotState:
        """Получить копию текущего состояния"""
        with self._lock:
            return RobotState(**self._state.__dict__)

    def get_field(self, field_name: str):
        """Получить значение одного поля"""
        with self._lock:
            return getattr(self._state, field_name)


# data_manager.py
class DataManager:
    """Управление waypoints и trajectories"""

    def __init__(self, points_path: Path, traj_path: Path, logger):
        self.points_path = points_path
        self.traj_path = traj_path
        self.log = logger
        self.waypoints: Dict[str, Dict] = {}
        self.trajectories: Dict[str, Dict] = {}

    def load_waypoints(self) -> Dict[str, Dict]:
        """Загрузить waypoints из файла"""
        try:
            with open(self.points_path, 'r', encoding='utf-8') as f:
                data = json.load(f)
                self.waypoints = {wp['name']: wp for wp in data['waypoints']}
                return self.waypoints
        except Exception as e:
            self.log.warning(f"Error loading waypoints: {e}")
            return {}

    def load_trajectories(self) -> Dict[str, Dict]:
        """Загрузить trajectories из файла"""
        try:
            with open(self.traj_path, 'r', encoding='utf-8') as f:
                data = json.load(f)
                self.trajectories = {traj['name']: traj for traj in data['trajectories']}
                return self.trajectories
        except Exception as e:
            self.log.warning(f"Error loading trajectories: {e}")
            return {}

    def get_waypoint(self, name: str) -> Dict:
        """Получить waypoint по имени"""
        if name not in self.waypoints:
            raise ValueError(f"Waypoint '{name}' not found")
        return self.waypoints[name]

    def get_tcp_pose(self, waypoint_name: str) -> List[float]:
        """Получить TCP позицию из waypoint"""
        wp = self.get_waypoint(waypoint_name)
        pos = wp['tcp']
        return [pos['x'], pos['y'], pos['z'], pos['Rx'], pos['Ry'], pos['Rz']]

    def get_joint_pose(self, waypoint_name: str) -> List[float]:
        """Получить углы суставов из waypoint"""
        wp = self.get_waypoint(waypoint_name)
        joints = wp['joints']
        return [joints['J1'], joints['J2'], joints['J3'],
                joints['J4'], joints['J5'], joints['J6']]

    def get_move_params(self, waypoint_name: str) -> Dict[str, float]:
        """Получить параметры движения из waypoint"""
        wp = self.get_waypoint(waypoint_name)
        return {
            'speed': float(wp['speed']),
            'accel': float(wp['accel']),
            'blend': float(wp['blend'])
        }


# motion_controller.py
class MotionController:
    """Управление движением робота"""

    def __init__(self, robot_api, data_manager, logger, user_cs):
        self.robot = robot_api
        self.data = data_manager
        self.log = logger
        self.user_cs = user_cs
        # self.base = CoordinateSystem((0.0, 0.0, 0.0, 0.0, 0.0, 0.0))

    @staticmethod
    def normalize_ratio(value) -> float:
        """Нормализует значение в диапазон [0.0, 1.0]"""
        try:
            float_val = float(value)
        except Exception:
            return 0.0

        if math.isnan(float_val) or math.isinf(float_val):
            return 0.0
        return max(0.0, min(1.0, float_val))

    def add_waypoint_line(self, tcp_pose: List[float],
                          speed: float, accel: float, blend: float):
        """Добавить waypoint для линейного движения"""
        n_speed = self.normalize_ratio(speed)
        n_accel = self.normalize_ratio(accel)

        if n_speed != speed or n_accel != accel:
            self.log.debug(
                f"Line motion params normalized: "
                f"speed {speed}→{n_speed}, accel {accel}→{n_accel}"
            )

        self.robot.motion.linear.add_new_waypoint(
            tcp_pose=tcp_pose,
            speed=n_speed,
            accel=n_accel,
            blend=blend,
            orientation_units='deg',
            coordinate_system=self.user_cs
        )

    def add_waypoint_joint(self, angle_pose: List[float],
                           speed: float, accel: float, blend: float):
        """Добавить waypoint для движения по суставам"""
        self.robot.motion.joint.add_new_waypoint(
            angle_pose=angle_pose,
            speed=speed,
            accel=accel,
            blend=blend,
            units='deg',
            coordinate_system=self.user_cs
        )

    def wait_motion_stopped(self,
                            linear_deadband: float = 0.01,
                            angular_deadband: float = 0.02,
                            hold_time: float = 0.5,
                            await_sec: float = -1,
                            abort_event: Optional[threading.Event] = None,
                            require_motion_start: bool = True,
                            period_sec: float = 2.0) -> bool:
        """
        Ждать физической остановки робота после движения.
        Проверяет пустой буфер точек и фактические
        скорости act_qd / act_tcp_xd из RTD:
        они должны оставаться в пределах linear_deadband / angular_deadband
        непрерывно hold_time секунд.

        require_motion_start: сначала дождаться начала движения
        (буфер непустой или скорости не нулевые) — защита от ложного True,
        если ожидание запущено раньше, чем точки попадут в буфер.
        Если за period_sec движение так и не началось — вернуть True.
        """
        start = time.monotonic()
        quiet_since = None
        motion_seen = not require_motion_start

        while True:
            if abort_event is not None and abort_event.is_set():
                self.log.info("wait motion stopped: aborted")
                return False

            if not self.robot.is_connected():
                self.robot.state.update(last_error=LastError.err_connection_lost)
                self.log.error("wait motion stopped: connection lost")
                return False

            try:
                rtd = self.robot._rtd_receiver.get_data()
            except Exception as e:
                self.log.error(f"wait motion stopped: failed to read RTD: {e}")
                return False
            moving = (
                    any(
                        abs(joint_velocity) > angular_deadband
                        for joint_velocity in rtd.act_qd
                    )
                    or any(
                abs(tcp_linear_velocity) > linear_deadband
                for tcp_linear_velocity in rtd.act_tcp_xd[:3]
            )
                    or any(
                abs(tcp_angular_velocity) > angular_deadband
                for tcp_angular_velocity in rtd.act_tcp_xd[3:]
            )
            )

            if not motion_seen:
                if rtd.buff_fill > 0 or moving:
                    motion_seen = True
                elif time.monotonic() - start >= period_sec:
                    print("wait motion stopped: motion never started, skip")
                    return True

            elif rtd.buff_fill <= 0 and not moving:
                if quiet_since is None:
                    quiet_since = time.monotonic()
                elif time.monotonic() - quiet_since >= hold_time:
                    return True
            else:
                quiet_since = None

            if motion_seen and await_sec >= 0 and time.monotonic() - start >= await_sec:
                self.log.warning("wait motion stopped: timeout")
                return False

            time.sleep(0.01)


# io_controller.py
class IOController:
    """Управление цифровыми входами/выходами"""

    def __init__(self, robot_api, logger, num_ios: int,
                 pause_di_index: Optional[int] = None):
        self.robot = robot_api
        self.log = logger
        self.num_ios = num_ios
        # self.idx, self.current = self.robot.io.analog.get_input(2)
        # print(f"{self.idx}, {self.current:.1f} mA")

        if pause_di_index is not None:
            self.robot.io.digital.set_input_function(pause_di_index, 'pause')

    def control_digital_outputs(self, index: int, value: bool) -> bool:
        """Управление цифровым выходом"""
        if not 0 <= index < self.num_ios:
            self.log.error(f"Invalid output index: {index}")
            return False

        try:
            return self.robot.io.digital.set_output(index=index, value=value)
        except Exception as e:
            self.robot.state.update(last_error=LastError.err_io_write)
            self.log.error(f"Error setting output {index}: {e}")
            return False

    # ── Символическое управление по карте io_map ────────────────────────────

    def set_do(self, do: DO, value: bool) -> bool:
        """Установить выход по имени из io_map."""
        try:
            ok = self.control_digital_outputs(int(do), value)
            self.log.debug(f"DO {do.name} = {value} -> {'OK' if ok else 'FAIL'}")
            return ok
        except Exception as e:
            self.robot.state.update(last_error=LastError.err_io_write)
            self.log.error(f"set_do {do.name}: {e}")
            return False

    def get_do(self, do: DO) -> bool:
        """Прочитать текущее состояние выхода по имени."""
        try:
            return self.robot.io.digital.get_output(int(do))
        except Exception as e:
            self.robot.state.update(last_error=LastError.err_io_read)
            self.log.error(f"get_do {do.name}: {e}")
            return False

    def get_di(self, di: DI) -> bool:
        """Прочитать вход по имени из io_map с учётом полярности DI_INVERT."""
        try:
            raw = self.robot.io.digital.get_input(int(di))
            return di_active(di, raw)
        except Exception as e:
            self.robot.state.update(last_error=LastError.err_io_read)
            self.log.error(f"get_di {di.name}: {e}")
            return False

    def wait_di(self, di: DI, value: bool, timeout: float,
                abort_event: Optional[threading.Event] = None) -> bool:
        """
        Прерываемое ожидание входа с тайм-аутом.
        Не использует API wait_input (тот не прерывается при СТОП).
        """
        deadline = time.monotonic() + timeout
        while True:
            if abort_event is not None and abort_event.is_set():
                self.log.info(f"wait_di {di.name}: aborted")
                return False
            try:
                if not self.robot.is_connected():
                    self.robot.state.update(last_error=LastError.err_connection_lost)
                    self.log.error(f"wait_di {di.name}: connection lost")
                    return False
            except Exception:
                return False
            if self.get_di(di) == bool(value):
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(IO_POLL_SEC)

    def machine_di(self, m: int, role: str) -> bool:
        return self.get_di(MACHINE_DI[m][role])

    @staticmethod
    def machine_sim_di(m: int, role: str) -> bool:
        return MACHINE_DI_SIM[m][role]

    def machine_do(self, m: int, role: str, value: bool) -> bool:
        return self.set_do(MACHINE_DO[m][role], value)

    def gripper_di(self, g: int, role: str) -> bool:
        return self.get_di(GRIPPER_DI[g][role])

    @staticmethod
    def gripper_sim_di(g: int, role: str) -> bool:
        return GRIPPER_DI_SIM[g][role]

    def gripper_do(self, g: int, value: bool) -> bool:
        return self.set_do(GRIPPER_DO[g], value)

    def snapshot_inputs(self) -> Dict[str, bool]:
        snap = {}
        for di in DI:
            snap[di.name] = self.get_di(di)
        # print(f"{self.idx}, {self.current:.1f} mA")
        return snap

    def snapshot_outputs(self) -> Dict[str, bool]:
        snap = {}
        for do in DO:
            snap[do.name] = self.get_do(do)
        return snap


# signal_monitor.py
class SignalMonitor:
    """Поток чтения сигналов: кэш DI/DO для GUI."""

    def __init__(self, rc, io_controller, state_manager, logger,
                 heartbeat_cb=None, interval: float = 0.1,
                 mb_interval: float = 0.2):
        self.rc = rc
        self.io = io_controller
        self.state = state_manager
        self.log = logger
        self._hb = heartbeat_cb
        self._interval = interval
        self._mb_interval = mb_interval
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._mb_thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop,
                                        name="SignalMonitorThread",
                                        daemon=True)
        self._thread.start()

        self._mb_thread = threading.Thread(target=self._mb_loop,
                                           name="MBSignalMonitorThread",
                                           daemon=True)
        self._mb_thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.state.update(
                    signals=self.io.snapshot_inputs(),
                    outputs=self.io.snapshot_outputs(),
                    signals_ts=time.time(),
                )
            except Exception as e:
                self.log.debug(f"SignalMonitor read error: {e}")
            if self._hb:
                try:
                    self._hb('signals')
                except Exception:
                    pass
            time.sleep(self._interval)

    def _mb_loop(self) -> None:
        while not self._stop.is_set():
            # modbus TCP
            try:
                self.state.update(
                    mb_signals=self.rc.snapshot_mb_inputs(),
                )
            except Exception as e:
                self.log.debug(f"Modbus TCP signals read error: {e}")
            if self._hb:
                try:
                    self._hb('modbus TCP')
                except Exception:
                    pass
            time.sleep(self._mb_interval)


# telemetry_monitor.py
class TelemetryMonitor:
    """Мониторинг телеметрии"""

    def __init__(self, robot_api, state_manager, logger):
        self.robot = robot_api
        self.state = state_manager
        self.log = logger

    def update(self):
        """Обновить телеметрию"""
        try:
            tcp = self.robot.motion.linear.get_actual_position()
            joints = self.robot.motion.joint.get_actual_position()
            mode = self.robot.motion.mode.get()

            self.state.update(
                tcp_position=list(tcp),
                joint_position=list(joints),
                mode=mode
            )
        except Exception as e:
            self.state.update(last_error=str(e))
            self.log.debug(f"Telemetry error: {e}")

    def check_controller_state(self):
        """Проверить состояние контроллера"""
        try:
            safety = self.robot.safety.status.get()
            ctrl = self.robot.controller.state.get()

            self.state.update(
                safety_status=safety,
                controller_state=ctrl
            )

            if safety == Iss.fault.name or ctrl == Ics.failure.name:
                self.log.error("Manipulator Error (fault/failure)")
        except Exception as e:
            self.state.update(last_error=LastError.err_check_state)
            self.log.error(f"CheckControllerState error: {e}")


# robot_controller.py
class RobotController:
    """Главный контроллер робота"""

    def __init__(self, robot_ip: str, cmd_queue: Queue, logger, heartbeat_cb=None,
                 *, status_manager=None, journal_manager=None):
        self.koeff = 1  # speed coefficient
        self.log = logger
        self.gui_log = logger.getChild("gui")
        self.motion_log = logger.getChild("motion")
        self.cmd_queue = cmd_queue
        self.stop_event = threading.Event()
        self._heartbeat_cb = heartbeat_cb
        self.params = {}
        self._operation_parameters_lock = threading.Lock()
        self._operation_parameters = None
        # self._msg_queue = msg_queue

        # Robot API (SIM при ROBOPRO_SIM=1)
        try:
            self.Robot = create_robot_api(robot_ip, logger)
        except VersionError as e:
            self.log.critical(f"Robot API version mismatch: {e}")
            self._register_api_init_error(status_manager, journal_manager)
            raise
        except Exception as e:
            self.log.critical(f"Robot API init failed: {e}")
            self.Robot = None
            self._register_api_init_error(status_manager, journal_manager)

        # Компоненты
        self.state = StateManager()
        self._active_machines = {1: True, 2: True}
        self._active_machines_lock = threading.Lock()
        self.data = DataManager(POINTS_PATH, TRAJ_PATH, logger)
        # Раскомментить для отладки с манипулятором по месту Uncomment
        self.base = CoordinateSystem((0.0, 0.0, 0.0, 0.0, 0.0, 0.0), orientation_units='deg')
        # self.user_cs = self.base.rotate(drz=-2.0)
        # print(self.user_cs.get("pose"))

        self.mc = MotionController(self.Robot, self.data, logger, self.base)
        self.io = IOController(self.Robot, logger, NUM_DIGITAL_IO,
                               pause_di_index=PAUSE_DI_INDEX)
        self.telemetry = TelemetryMonitor(self.Robot, self.state, logger)
        self.signal_monitor = SignalMonitor(self, self.io, self.state, logger,
                                            heartbeat_cb=heartbeat_cb)
        self.signal_monitor.start()

        self.ModbusRTUHandler = ModbusRTUManager(rc=self,
                                                 logger=self.log,
                                                 heartbeat_cb=heartbeat_cb,
                                                 status_manager=status_manager,
                                                 journal_manager=journal_manager)
        self.ModbusRTUHandlerThread = threading.Thread(
            target=self.ModbusRTUHandler.run_sync_client,
            name="ModbusRTUHandlerThread", daemon=True)
        self.ModbusRTUHandlerThread.start()

        self.ModbusTCPHandler = ModbusTCPManager(logger=self.log,
                                                 heartbeat_cb=heartbeat_cb)
        self.ModbusTCPHandlerThread = threading.Thread(
            target=self.ModbusTCPHandler.run_sync_client,
            name="ModbusTCPHandlerThread", daemon=True)
        self.ModbusTCPHandlerThread.start()

        self.Blinker = Blinker(self.ModbusRTUHandler.client, self.log)

        # Загрузка
        self.data.load_waypoints()
        self.data.load_trajectories()

        # Состояние для joystick
        self._joystick_running = False
        self._joystick_thread = None
        self._nearest_info = None
        self._nearest_boot_done = False

        # Ожидание физической остановки движения (отдельный поток)
        self.wait_traj = None  # траектория, для которой ждём остановки
        self.waiter_active = False
        self.wait_gen = 0
        self.motion_abort = threading.Event()

        # Индикация WB-LED по состоянию робота
        self.led_state = LedStateController(
            self, self.Blinker, self.log, interval=LED_POLL_SEC)
        self.led_state.start()

    def _register_api_init_error(self, status_manager, journal_manager):
        if status_manager is None:
            return

        code = "E-001"
        try:
            if status_manager.activate_error(code) and journal_manager is not None:
                title = status_manager.get_catalog()[code]["title"]
                journal_manager.log_alert(code, title, severity="critical", source="robot_api")
        except Exception:
            self.log.exception("Не удалось зарегистрировать пользовательскую ошибку E-001")

    # ---------- Публичные методы (используемые извне) ----------

    def set_operation_parameters(self, params):
        with self._operation_parameters_lock:
            self._operation_parameters = params

    def get_operation_parameters(self):
        with self._operation_parameters_lock:
            if self._operation_parameters is None:
                return None
            return dict(self._operation_parameters)

    def set_actual_speed(self, speed):
        self.koeff = float(speed / 100)

    def get_state_snapshot(self) -> RobotState:
        return self.state.get_snapshot()

    def get_active_machines(self) -> Dict[int, bool]:
        with self._active_machines_lock:
            return dict(self._active_machines)

    def is_machine_active(self, m: int) -> bool:
        with self._active_machines_lock:
            return bool(self._active_machines.get(int(m), True))

    def _machine_has_work(self, m: int) -> bool:
        auto_cycle = getattr(self, 'auto_cycle', None)
        flags = getattr(auto_cycle, 'flags', None)
        if flags is not None:
            is_load = bool(flags.is_machine_load.get(m))
            machine_addr = flags.machine_addr.get(m)
            place_addr = flags.place_addr.get(m)
        else:
            state_flags = self.state.get_field('flags') or {}
            is_load = bool((state_flags.get('is_machine_load') or {}).get(m))
            machine_addr = (state_flags.get('machine_addr') or {}).get(m)
            place_addr = (state_flags.get('place_addr') or {}).get(m)
        return is_load or machine_addr is not None or place_addr is not None

    def set_machine_active(self, m: int, active: bool) -> bool:
        m = int(m)
        if m not in (1, 2):
            return False
        with self._active_machines_lock:
            auto_cycle = getattr(self, 'auto_cycle', None)
            if auto_cycle is not None and auto_cycle.is_active():
                return False
            if not active and self._machine_has_work(m):
                return False
            self._active_machines[m] = bool(active)
            snapshot = dict(self._active_machines)
        self.state.update(active_machines=snapshot)
        return True

    def get_waypoints_snapshot(self) -> dict:
        return dict(self.data.waypoints)

    def get_trajectories_snapshot(self) -> dict:
        return dict(self.data.trajectories)

    def get_current_tcp_position(self) -> List[float]:
        return self.state.get_field('tcp_position')

    def get_current_joint_position(self) -> List[float]:
        return self.state.get_field('joint_position')

    def get_controller_state(self) -> str:
        return self.state.get_field('controller_state')

    def get_nearest_info(self):
        return self._nearest_info or None

    def get_modbus_di(self, mb_di: DIModbus) -> bool:
        """Прочитать вход по имени из io_map с учётом полярности DI_INVERT."""
        try:
            raw = self.ModbusTCPHandler.reg_result.bits[int(mb_di)]
            return di_mb_active(mb_di, raw)
        except Exception as e:
            self.state.update(last_error=LastError.err_modbus_tcp_reading)
            # self.log.error(f"get_modbus_di {mb_di.name}: {e}")
            return False

    def snapshot_mb_inputs(self) -> Dict[str, bool]:
        snap = {}
        for mb_di in DIModbus:
            snap[mb_di.name] = self.get_modbus_di(mb_di)
        return snap

    def machine_mb_di(self, m: int, role: str) -> bool:
        return self.get_modbus_di(MACHINE_MB_DI[m][role])

    def wait_mb_di(self, mb_di: DIModbus, value: bool, timeout: float,
                   abort_event: Optional[threading.Event] = None) -> bool:
        """Прерываемое ожидание Modbus-входа с тайм-аутом."""
        deadline = time.monotonic() + timeout
        while True:
            if abort_event is not None and abort_event.is_set():
                self.log.info(f"wait_mb_di {mb_di.name}: aborted")
                return False
            # print(mb_di.name)
            # print(getattr(SIM_DI, f'{mb_di.name}_SIM'))
            if self.get_modbus_di(mb_di) == bool(value) or getattr(SIM_DI, f'{mb_di.name}_SIM') == True:
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(IO_POLL_SEC)

    def message(self, text: str, level: str = 'info',
                source: str = 'gui') -> None:
        """Message(text): лог + очередь GUI-журнала + state."""
        log = self.gui_log if source == 'gui' else self.log.getChild(source)
        if level == 'error':
            log.error(text)
        elif level == 'warning':
            log.warning(text)
        else:
            log.info(text)
        self.state.update(last_message=text)

    # ---------- Автоцикл ----------

    def start_auto_cycle(self) -> None:
        """Запуск автоцикла (отдельный поток)."""
        active = self.get_active_machines()
        if not any(active.values()):
            self.message(
                "Автоцикл: оба станка отключены — запуск запрещён", 'error')
            return
        if getattr(self, 'auto_cycle', None) is None:
            self.auto_cycle = AutoCycle(self, self.log, self.Blinker,
                                        heartbeat_cb=self._heartbeat_cb)
        if not self.auto_cycle.is_alive():
            self.auto_cycle.start()
        self.auto_cycle.request_start()
        self.message("Автоцикл: запрошен СТАРТ")

    def stop_auto_cycle(self) -> None:
        """Стоп автоцикла: hold и полный сброс памяти цикла."""
        if getattr(self, 'auto_cycle', None) is not None:
            self.auto_cycle.request_stop()
        self.message("Автоцикл: запрошен СТОП со сбросом")

    def pause_auto_cycle(self) -> None:
        """Пауза автоцикла с сохранением состояния (вне цикла — пауза движения)."""
        auto_cycle = getattr(self, 'auto_cycle', None)
        if auto_cycle is not None and auto_cycle.is_active():
            auto_cycle.request_pause()
            self.message("Автоцикл: пауза")
        else:
            self.manipulator_pause_drive()
            self.message("Движение: пауза")

    def set_engineer_mode(self, enabled: bool) -> None:
        """Включает/выключает индикацию режима инженера."""
        self.state.update(engineer_mode=bool(enabled))
        self.log.info(
            f"Engineer mode: {'enabled' if enabled else 'disabled'}")

    # ---------- Управление режимами ----------

    def manipulator_power_control(self, power_on: int) -> None:
        """Управление питанием манипулятора"""
        try:
            if power_on == 0:
                # self.Robot.controller.state.set('off', await_sec=10)
                self.Robot.controller.state.set(str(ControllerState.off.name), await_sec=10)
                self.state.update(powered=False, last_command="PowerOff")
                self.log.info("Manipulator deactivated")
            elif power_on == 1:
                self.run_controller()
                self.state.update(powered=True, last_command="PowerOn")
                self.log.info("Manipulator powered")
            else:
                self.log.warning(f"Unknown power command: {power_on}")
        except FunctionTimeOutError as e:
            self.state.update(last_error=LastError.err_switching_power_state)
            self.log.error(f"Timeout switching power state: {e}")
        except Exception as e:
            self.state.update(last_error=LastError.err_power_control)
            self.log.error(f"Error in power control: {e}")

    def manipulator_stop_drive(self) -> None:
        """Остановка движения"""
        try:
            # self.Robot.motion.mode.set('hold')
            self.Robot.motion.mode.set(str(MotionMode.hold.name))
        except Exception as e:
            self.state.update(last_error=LastError.err_switching_stop_mode)
            self.log.error(f"Stop Mode Switching Error: {e}")

    def manipulator_pause_drive(self) -> None:
        """Приостановка движения (Пауза)"""
        try:
            self.Robot.motion.mode.set('pause')
        except Exception as e:
            self.state.update(last_error=LastError.err_switching_pause_mode)
            self.log.error(f"Pause Mode Switching Error: {e}")

    def manipulator_free_drive(self, free_drive: int) -> None:
        """Режим свободного движения"""
        try:
            if free_drive == 1:
                self.log.info("Activating Zero Gravity Mode")
                self.Robot.motion.free_drive()
                self.state.update(free_drive=True, mode='hold')
            elif free_drive == 0:
                self.log.info("Deactivating Zero Gravity Mode")
                # self.Robot.motion.mode.set('hold')
                self.Robot.motion.mode.set(str(MotionMode.hold.name))
                self.state.update(free_drive=False, mode='hold')
            else:
                self.log.warning(f"Unknown free drive command: {free_drive}")
        except Exception as e:
            self.state.update(last_error=LastError.err_switching_zero_gravity)
            self.log.error(f"Zero Gravity Mode Switching Error: {e}")

    def run_controller(self):
        """Запуск контроллера в режим RUN"""
        try:
            # if self.Robot.controller.state.get() != 'run':
            if self.Robot.controller.state.get() != str(ControllerState.run.name):
                # self.Robot.controller.state.set('off', await_sec=1)
                self.Robot.controller.state.set(str(ControllerState.off.name), await_sec=1)
                # self.Robot.controller.state.set('run', await_sec=10)
                self.Robot.controller.state.set(str(ControllerState.run.name), await_sec=10)
        except Exception as e:
            self.state.update(last_error=LastError.err_switching_run_mode)
            self.log.error(f"Run Mode Switching Error: {e}")

    # ---------- Движение ----------

    def move_to_point(self, point_name: str, motion: str = 'line') -> None:
        """Движение к точке по имени"""
        if point_name not in self.data.waypoints:
            raise ValueError(f"Waypoint {point_name} not found")

        tcp_pose = self.data.get_tcp_pose(point_name)
        joint_pose = self.data.get_joint_pose(point_name)
        params = self.data.get_move_params(point_name)

        is_joint = motion == 'joint'
        if is_joint:
            speed = params['speed'] * self.koeff
            target = tuple(joint_pose)
            self.mc.add_waypoint_joint(
                joint_pose,
                speed,
                params['accel'],
                params['blend']
            )
            message = "MOVE %s JOINT [%.2f,%.2f,%.2f,%.2f,%.2f,%.2f] V=%.15g"
        else:
            speed = params['speed'] / 100 * self.koeff
            target = tuple(tcp_pose)
            self.mc.add_waypoint_line(
                tcp_pose,
                speed,
                params['accel'] / 100,
                params['blend'] / 100
            )
            message = "MOVE %s LINE [%.3f,%.3f,%.3f,%.2f,%.2f,%.2f] V=%.15g"

        # self.Robot.motion.mode.set(MotionMode.move)
        self.Robot.motion.mode.set("move")
        self.state.update(mode='move', last_command=f"MoveToPoint:{point_name}")
        # AZRP: прежнее сообщение заменено записью с параметрами передачи.
        # self.log.info(f"Moving to point '{point_name}'")
        if not is_joint:
            speed = self.mc.normalize_ratio(speed)
        self.motion_log.info(message, point_name, *target, speed)

    def execute_trajectory(self, trajectory: RobotTrajectories) -> bool:
        """
        Выполнить траекторию.
        Returns: True — старт состоялся (вотер ожидания запущен),
                 False — отклонена (не в run / нет данных / ошибка).
        """
        self.state.update(last_error=0)
        if self.state.get_field('controller_state') != 'run':
            self.state.update(
                trajectory_state=trajectory.value + BLOCK,
                last_error=LastError.err_not_ready
            )
            self.log.error("Trajectory rejected: manipulator not in run state")
            return False

        try:
            self.data.load_waypoints()
            self.data.load_trajectories()
            if trajectory.name not in self.data.trajectories:
                raise ValueError(f"No trajectory mapped for {trajectory}")

            problems = self.trajectory_preflight(trajectory.name)
            if problems:
                self.message(
                    f"Траектория {trajectory.name}: не готовы точки: "
                    f"{', '.join(problems[:5])}", 'error')
                self.state.update(
                    trajectory_state=trajectory.value + BLOCK,
                    last_error=LastError.err_waypoint)
                return False

            nearest_point = self.find_nearest_waypoint()
            nearest_wp = nearest_point.get("waypoint")

            return self.exec_available_trajectory(nearest_wp, trajectory)

        except FunctionTimeOutError as e:
            self.state.update(last_error=LastError.err_timeout_trajectory)
            self.log.error(f"Timeout executing trajectory: {e}")
            return False
        except Exception as e:
            self.state.update(last_error=LastError.err_common_trajectory)
            self.log.error(f"EXECUTE_TRAJECTORY failed: {e}")
            return False

    def exec_available_trajectory(self, nearest_wp, trajectory) -> bool:
        """Выполнить доступную траекторию. Returns: True — вотер запущен."""
        wp_available = True  # commissioning
        if wp_available:  # trajectory.name in available_trajectories.get(nearest_wp) # commissioning
            for position in self.data.trajectories[trajectory.name]['positions']:
                self.cmd_queue.put(
                    Command(
                        CmdType.MOVE_TO_POINT,
                        {"name": position.get("name"),
                         "motion": position.get("motion", "joint")},
                        source="GUI"
                    )
                )

            # self.Robot.motion.mode.set(MotionMode.move)
            self.Robot.motion.mode.set('move')
            # self.state.update(mode='move', last_command=trajectory.name)
            self.log.info(f"Executing trajectory: {trajectory.name}")

            if trajectory:
                self.state.update(trajectory_state=trajectory.value + EXECUTION)

            # Неблокирующее ожидание физической остановки в отдельном потоке;
            # trajectory_state -> FINISHED/EXCEPTION обработается в MOTION_DONE
            self.start_stopped_wait(trajectory)
            return True
        else:
            self.state.update(
                trajectory_state=trajectory.value + BLOCK,
                last_error=LastError.err_choose_trajectory
            )
            self.log.error("Can't move by selected trajectory from current point!")
            return False

    # ---------- Синхронные примитивы для потока автоцикла ----------

    def trajectory_preflight(self, trajectory_name: str) -> List[str]:
        """Список точек траектории, которые не обучены/не существуют."""
        problems: List[str] = []
        traj = self.data.trajectories.get(trajectory_name)
        if traj is None:
            return [f"<траектория {trajectory_name}>"]
        for pos in traj.get('positions', []):
            name = pos.get('name')
            wp = self.data.waypoints.get(name)
            if wp is None:
                problems.append(name)
                continue
            tcp = wp.get('tcp', {})
            try:
                x, y, z = (float(tcp.get(k, 0.0)) for k in ('x', 'y', 'z'))
            except (TypeError, ValueError):
                problems.append(name)
                continue
            if x == 0.0 and y == 0.0 and z == 0.0:
                problems.append(name)
        return problems

    def execute_trajectory_sync(self, trajectory, abort_event=None,
                                timeout: float = -1) -> bool:
        """
        Блокирующее выполнение траектории для потока автоцикла.
        Возвращает True, если движение завершилось штатно (физически остановилось).
        """
        if not self.execute_trajectory(trajectory):
            return False
        ev = abort_event if abort_event is not None else self.motion_abort
        return self.mc.wait_motion_stopped(abort_event=ev,
                                           require_motion_start=True)

    def move_to_point_sync(self, point_name: str, motion: str = 'joint',
                           abort_event=None) -> bool:
        """Блокирующее перемещение к точке для потока автоцикла."""
        try:
            self.move_to_point(point_name, motion)
            ev = abort_event if abort_event is not None else self.motion_abort
            return self.mc.wait_motion_stopped(abort_event=ev,
                                               require_motion_start=True)
        except Exception as e:
            self.state.update(last_error=LastError.err_waypoint_not_taught)
            self.log.error(f"move_to_point_sync {point_name}: {e}")
            return False

    # ---------- Грипперы ----------
    def execute_gripper_1(self, clamp: bool) -> None:
        """Выполнение основной команды Гриппера 1"""
        self.state.update(last_error=0)

        if self.state.get_field('controller_state') != 'run':
            self.state.update(
                gripper1_state=BLOCK,
                last_error=LastError.err_not_ready
            )
            self.log.error("Gripper command rejected: manipulator not in run state")
            return

        try:
            self.state.update(gripper1_state=EXECUTION)

            success = self.io.control_digital_outputs(GRIPPER_1_DO_INDEX, clamp)

            if success:
                self.state.update(gripper1_cmd=clamp, gripper1_state=FINISHED)
                self.log.info(f"Gripper 1: {'CLAMPED' if clamp else 'RELEASED'}")
            else:
                self.state.update(gripper1_state=EXCEPTION, last_error=LastError.err_gripper1_cmd)
                self.log.error(f"Failed to execute gripper 1 command")

        except Exception as e:
            self.state.update(gripper1_state=EXCEPTION, last_error=LastError.err_gripper1_cmd)
            self.log.error(f"Error executing gripper 1 command: {e}")

    def execute_gripper_2(self, clamp: bool) -> None:
        """Выполнение основной команды Гриппера 2"""
        self.state.update(last_error=0)

        if self.state.get_field('controller_state') != 'run':
            self.state.update(
                gripper2_state=BLOCK,
                last_error=LastError.err_not_ready
            )
            self.log.error("Gripper command rejected: manipulator not in run state")
            return

        try:
            self.state.update(gripper2_state=EXECUTION)

            success = self.io.control_digital_outputs(GRIPPER_2_DO_INDEX, clamp)

            if success:
                self.state.update(gripper2_cmd=clamp, gripper2_state=FINISHED)
                self.log.info(f"Gripper 2: {'CLAMPED' if clamp else 'RELEASED'}")
            else:
                self.state.update(gripper2_state=EXCEPTION, last_error=LastError.err_gripper2_cmd)
                self.log.error(f"Failed to execute gripper 2 command")

        except Exception as e:
            self.state.update(gripper2_state=EXCEPTION, last_error=LastError.err_gripper2_cmd)
            self.log.error(f"Error executing gripper 2 command: {e}")

    # ---------- Утилиты ----------

    def find_nearest_waypoint(self) -> dict:
        """Найти ближайший waypoint"""
        current_tcp = self.get_current_tcp_position()

        self.data.load_waypoints()
        self.data.load_trajectories()

        best_name = None
        best_dist = float("inf")

        for name, wp in self.data.waypoints.items():
            tcp = wp.get("tcp")
            dist = math.sqrt(
                (current_tcp[0] - float(tcp["x"])) ** 2 +
                (current_tcp[1] - float(tcp["y"])) ** 2 +
                (current_tcp[2] - float(tcp["z"])) ** 2
            )
            if dist < best_dist:
                best_dist, best_name = dist, name

        try:
            self.state.update(current_point=getattr(RobotPoints, best_name).value)
        except AttributeError:
            pass
            # print('Trajectory not found')

        if best_name is None:
            info = {"waypoint": "", "distance": 0.0, "trajectories": []}
            self._nearest_info = info
            return info

        traj_list = []
        for traj_name, traj in self.data.trajectories.items():
            for entry in traj.get("positions", []):
                if entry.get("name") == best_name:
                    traj_list.append(traj_name)
                    break

        info = {"waypoint": best_name, "distance": best_dist, "trajectories": traj_list}
        self._nearest_info = info
        # self.log.info(
        #     f"Nearest waypoint: {best_name}; "
        #     f"distance={best_dist:.3f}; trajectories={traj_list}"
        # )
        return info

    def _joystick_worker(self, coord_sys=None) -> None:
        """Worker для simple joystick"""
        self._joystick_running = True
        self.log.info("simple joystick started")
        try:
            if coord_sys is None:
                self.Robot.motion.simple_joystick()
            else:
                self.Robot.motion.simple_joystick(coordinate_system=coord_sys)
        except Exception as e:
            self.state.update(last_error=LastError.err_sj_activation)
            self.log.error(f"Error Simple Joystick activation: {e}")
        finally:
            self._joystick_running = False
            self.log.info("Simple joystick finished")

    def start_simple_joystick(self, coord_sys=None) -> None:
        """Запустить simple joystick"""
        if self._joystick_running and \
                self._joystick_thread and self._joystick_thread.is_alive():
            self.log.info("Simple joystick already running")
            return

        # self.run_controller()

        self._joystick_thread = threading.Thread(
            target=self._joystick_worker,
            args=(coord_sys,),
            name="SimpleJoystickThread",
            daemon=True
        )
        self._joystick_thread.start()

    # ---------- Ожидание остановки движения (отдельный поток) ----------

    def start_stopped_wait(self, trajectory) -> None:
        """
        Запустить поток ожидания физической остановки после движения
        по траектории. Не блокирует главный цикл.
        Результат приходит командой MOTION_DONE.
        """
        if self.waiter_active:
            # Предыдущая траектория ещё ожидается — прерываем её
            # и перезапускаем вотер под новой.
            self.motion_abort.set()
            self.wait_gen += 1
            self.waiter_active = False
            if self.wait_traj is not None:
                self.state.update(
                    trajectory_state=self.wait_traj.value + EXCEPTION,
                    last_error=LastError.err_timeout_trajectory)
        self.wait_traj = trajectory
        self.waiter_active = True
        self.launch_waiter()

    def launch_waiter(self) -> None:
        """Запустить поток-вотер с новым abort-ивентом и поколением (gen)."""
        self.wait_gen += 1
        self.motion_abort = threading.Event()
        threading.Thread(
            target=self.motion_wait_worker,
            args=(self.wait_gen, self.motion_abort),
            name="MotionWaitThread",
            daemon=True
        ).start()

    def motion_wait_worker(self, gen: int, abort_event: threading.Event) -> None:
        """Тело потока-вотера: ждёт остановки и ставит результат в cmd_queue."""
        try:
            ok = self.mc.wait_motion_stopped(
                await_sec=-1,
                abort_event=abort_event,
                require_motion_start=True,
            )
        except Exception as e:
            self.log.error(f"Motion wait worker failed: {e}")
            ok = False
        self.cmd_queue.put(Command(
            CmdType.MOTION_DONE, {'ok': ok, 'gen': gen}, source="RC"))

    def handle_motion_done(self, cmd: Command) -> None:
        """
        Обработка результата вотера в главном потоке:
        траектория -> FINISHED/EXCEPTION, при успехе — продолжение.
        """
        if cmd.payload.get('gen') != self.wait_gen:
            return  # устаревший результат (после STOP_MOVE/перезапуска)
        traj = self.wait_traj
        self.wait_traj = None
        self.waiter_active = False
        if traj is None:
            return
        if cmd.payload.get('ok'):
            self.state.update(trajectory_state=traj.value + FINISHED)
        else:
            self.state.update(trajectory_state=traj.value + EXCEPTION,
                              last_error=LastError.err_timeout_trajectory)

    def abort_stopped_wait(self) -> None:
        """Отменить ожидание (STOP_MOVE): траектория и действие — прерваны."""
        self.motion_abort.set()
        self.wait_gen += 1  # не валидируем результат умирающего потока
        self.waiter_active = False
        if self.wait_traj is not None:
            self.state.update(
                trajectory_state=self.wait_traj.value + EXCEPTION,
                last_error=LastError.err_timeout_trajectory)
            self.wait_traj = None

    # ---------- Главный цикл ----------

    def run(self) -> None:
        """Главный цикл контроллера"""
        while not self.stop_event.is_set():
            try:
                # Мониторинг
                if self.Robot is not None:
                    self.telemetry.check_controller_state()
                    self.telemetry.update()

                if self._heartbeat_cb:
                    try:
                        self._heartbeat_cb('rc')
                    except Exception:
                        pass

                # Получение команды
                try:
                    cmd: Command = self.cmd_queue.get(timeout=0.1)
                except Empty:
                    if not self._nearest_boot_done:
                        try:
                            self.find_nearest_waypoint()
                        except Exception as e:
                            self.log.exception(f"Initial nearest calc failed: {e}")
                    continue

                # ОБРАБОТКА КОМАНД
                if cmd.type == CmdType.POWER:
                    self.manipulator_power_control(cmd.payload['state'])

                elif cmd.type == CmdType.FREE_DRIVE:
                    self.manipulator_free_drive(cmd.payload['state'])

                elif cmd.type == CmdType.EXECUTE_TRAJECTORY:
                    self.data.load_waypoints()
                    self.execute_trajectory(RobotTrajectories(cmd.payload['num']))

                elif cmd.type == CmdType.MOVE_TO_POINT:
                    self.data.load_waypoints()
                    motion = cmd.payload.get('motion', 'line')
                    self.move_to_point(cmd.payload['name'], motion)

                elif cmd.type == CmdType.GRIPPER_CMD:
                    index = cmd.payload['index']
                    value = bool(cmd.payload['value'])
                    if index == GRIPPER_1_DO_INDEX:
                        self.execute_gripper_1(value)
                    elif index == GRIPPER_2_DO_INDEX:
                        self.execute_gripper_2(value)
                    else:
                        self.log.warning(f"Unknown gripper index: {index}")

                elif cmd.type == CmdType.REFRESH_WAYPOINTS:
                    self.data.load_waypoints()

                elif cmd.type == CmdType.STOP_MOVE:
                    self.manipulator_stop_drive()

                elif cmd.type == CmdType.PAUSE:
                    self.manipulator_pause_drive()

                elif cmd.type == CmdType.FIND_NEAREST:
                    self.find_nearest_waypoint()

                elif cmd.type == CmdType.START_SIMPLE_JOYSTICK:
                    self.start_simple_joystick(cmd.payload.get('coord_sys'))
                    # self.start_simple_joystick(self.user_cs)

                elif cmd.type == CmdType.MOTION_DONE:
                    self.handle_motion_done(cmd)

                elif cmd.type == CmdType.AUTO_START:
                    self.start_auto_cycle()

                elif cmd.type == CmdType.AUTO_STOP:
                    self.stop_auto_cycle()

                elif cmd.type == CmdType.AUTO_PAUSE:
                    self.pause_auto_cycle()

                elif cmd.type == CmdType.SHUTDOWN:
                    self.log.info("Shutdown command received")
                    break

                else:
                    self.log.warning(f"Unknown command type: {cmd.type}")

            except Exception as e:
                self.state.update(last_error=LastError.err_rc_loop)
                self.log.exception(f"Unhandled error in loop: {e}")

        self.log.info("RobotController stopped")

    def stop(self) -> None:
        """Остановка контроллера"""
        self.stop_event.set()
        self.motion_abort.set()
        if getattr(self, 'signal_monitor', None) is not None:
            self.signal_monitor.stop()
        if getattr(self, 'auto_cycle', None) is not None:
            self.auto_cycle.shutdown()
        if getattr(self, 'led_state', None) is not None:
            self.led_state.stop()
            self.led_state.join(timeout=2.0)
        self.Blinker.close()
        self.ModbusRTUHandler.stop()
        self.ModbusTCPHandler.stop()
