"""
Операции авто-цикла: движения и загрузка/выгрузка станка.

CycleFlags — единое хранилище флагов схемы (G1IsEmptyFlag, isMachineLoad,
LastWorkpiece, M_state, адреса). CycleOps собирает машины, грипперы и паллет
и реализует функции LoadWorkpiece / UnloadPart / PickWorkpiece /
PlacePartOnTable / InMachineG1/G2 / ExitMachine / ChuckAirBlast.
"""
from dataclasses import dataclass, field
from typing import Dict, Optional

from commands import RobotTrajectories
from gripper import Gripper
from io_map import DO
from machine import CncMachine
from pallet_manager import CellAddr, PalletManager
from states_modes_errors import MachineState, Result
from shelf_motion import (
    move_to_named_point_sync,
)


@dataclass
class CycleFlags:
    """Флаги (глобальное состояние авто-цикла)."""
    g1_is_empty: bool = True
    is_machine_load: Dict[int, bool] = field(
        default_factory=lambda: {1: False, 2: False})
    last_workpiece: Dict[int, bool] = field(
        default_factory=lambda: {1: False, 2: False})
    picked: Dict[int, bool] = field(
        default_factory=lambda: {1: False, 2: False})
    m_state: Dict[int, MachineState] = field(
        default_factory=lambda: {1: MachineState.NotActive,
                                 2: MachineState.NotActive})
    pick_addr: Dict[int, Optional[CellAddr]] = field(
        default_factory=lambda: {1: None, 2: None})
    machine_addr: Dict[int, Optional[CellAddr]] = field(
        default_factory=lambda: {1: None, 2: None})
    place_addr: Dict[int, Optional[CellAddr]] = field(
        default_factory=lambda: {1: None, 2: None})

    # pick_addr[m] — ячейка следующей заготовки, взятой/берущейся в гриппер 1.
    # machine_addr[m] — ячейка детали, которая сейчас находится в станке M.
    # place_addr[m] — ячейка, в которую нужно вернуть готовую деталь,
    #    снятую гриппером 2.
    # picked[m] — в этом вызове PickWorkpiece деталь была реально взята.

    def reset(self) -> None:
        self.g1_is_empty = True
        for m in (1, 2):
            self.is_machine_load[m] = False
            self.last_workpiece[m] = False
            self.m_state[m] = MachineState.NotActive
            self.picked[m] = False
            self.pick_addr[m] = None
            self.machine_addr[m] = None
            self.place_addr[m] = None


class CycleOps:
    """Операции цикла поверх RobotController (синхронные)."""

    def __init__(self, rc, logger, blinker, pallet=None):
        self.rc = rc
        self.log = logger
        self.gui = logger.getChild("gui.ops")
        self.machines = {1: CncMachine(1, rc, logger, blinker),
                         2: CncMachine(2, rc, logger, blinker)}
        self.grippers = {1: Gripper(1, rc, logger),
                         2: Gripper(2, rc, logger)}
        self.inside_machine = {1: False, 2: False}
        for m in (1, 2):
            self.machines[m].bind_ops(self)

        params = self.rc.get_operation_parameters()
        if params is not None:
            self.shelf = params["shelf"]
            self.row = (params["workpiece"] - 1) % 4
            self.col = (params["workpiece"] - 1) // 4
            print(self.shelf, self.row, self.col)

        self.pallet = pallet or PalletManager(rc, logger, self.shelf)

    # ── траектории ───────────────────────────────────────────────────────────

    def traj(self, name: str):
        return RobotTrajectories[name]

    def cell_state_name(self, addr) -> str:
        if addr is None:
            return "?"
        cell = self.pallet.get_cell(addr)
        return cell.state.name if cell is not None else "?"

    def inside_any(self) -> bool:
        return any(self.inside_machine.values())

    def reset_memory(self) -> None:
        """Сброс памяти о заготовках/деталях. inside_machine — safety."""
        self.pallet.reset_memory()

    def require_outside(self) -> bool:
        if self.inside_any():
            self.rc.message(
                "Движение запрещено: робот не подтвердил выход из станка",
                'error')
            return False
        return True

    # ── глобальные движения (MoveTo/LinTo из схемы) ─────────────────────────

    def init_move(self, abort=None) -> bool:
        """InitMove(): MoveTo(BGIntP011); MoveTo(BGIntP010)."""
        self.rc.tool.set((0.0, 0.0, 0.0, 0.0, 0.0, 0.0))
        if not self.require_outside():
            return False
        return self.rc.execute_trajectory_sync(
            self.traj('tBGIntP010_To_BGIntP011'), abort)

    def move_to_common_point(self, abort=None) -> bool:
        """MoveTo(BG1IntP010) — точка."""
        return self.rc.move_to_point_sync(f"BG1IntP010", 'joint', abort)

    def move_from_g_int(self, m: int, abort=None) -> bool:
        """MoveFromGInt(M): LinTo(BG[M]P010); LinTo(BG[M]P020)."""
        if not self.require_outside():
            return False
        return self.rc.execute_trajectory_sync(
            self.traj(f"tBGIntP010_To_BGM{m}P020"), abort)

    def move_to_g_int(self, m: int, abort=None) -> bool:
        """MoveToGInt(M): возврат в исходную точку."""
        if not self.require_outside():
            return False
        return self.rc.execute_trajectory_sync(
            self.traj(f"tBGM{m}P020_To_BGIntP010"), abort)

    def move_to_safe(self, m: int, abort=None) -> bool:
        """MoveTo(BG[M]P020) — точка смены гриппера."""
        if not self.require_outside():
            return False
        return self.rc.move_to_point_sync(f"BGM{m}P020", 'joint', abort)

    def exit_machine(self, g: int, m: int, from_point, abort=None) -> Result:
        """ExitMachine(G,M): из точки внутри станка — в точку готовности B[G][M]P010."""
        p010 = f"EG{g}M{m}P010"
        if from_point and from_point != p010:
            if g == 1:
                suffix = from_point[-4:]
                if not self.rc.execute_trajectory_sync(
                        self.traj(f"tEG{g}M{m}{suffix}_To_EG{g}M{m}P010"), abort):
                    return Result.Error
            else:
                if not self.rc.execute_trajectory_sync(
                        self.traj(f"tEG2M{m}P020_To_EG2M{m}P010"), abort):
                    return Result.Error
        if not self.rc.execute_trajectory_sync(
                self.traj(f"tEG{g}M{m}P010_To_BG{g}M{m}P010"), abort):
            return Result.Error
        self.inside_machine[m] = False
        return Result.NoError

    # ── движение внутри станка ──────────────────────────────────────────────

    def in_machine_g1(self, m: int, abort=None) -> Result:
        """InMachineG1(M): LinTo(EG1M[m]P0i), i=10..40, проверка состояния."""
        self.inside_machine[m] = True
        for i in (10, 20, 30, 40):
            if i == 10:
                seg = f"tBG1M{m}P010_To_EG1M{m}P010"
            else:
                seg = f"tEG1M{m}P0{i - 10}_To_EG1M{m}P0{i}"
            if not self.rc.execute_trajectory_sync(self.traj(seg), abort):
                return Result.Error
            if self.machines[m].check_machine_state() != Result.NoError:
                if self.exit_machine(1, m, f"EG1M{m}P0{i}", abort) != Result.NoError:
                    self.rc.message(
                        f"Авария: не удалось выйти из станка M{m}", 'error')
                return Result.Error
        return Result.NoError

    def in_machine_g2(self, m: int, abort=None) -> Result:
        """InMachineG2(M): LinTo(EG2M[m]P0i), i=10..20, проверка состояния."""
        self.inside_machine[m] = True
        for i in (10, 20):
            if i == 10:
                seg = f"tBG2M{m}P010_To_EG2M{m}P010"
            else:
                seg = f"tEG2M{m}P010_To_EG2M{m}P020_S"
            if not self.rc.execute_trajectory_sync(self.traj(seg), abort):
                return Result.Error
            if self.machines[m].check_machine_state() != Result.NoError:
                if self.exit_machine(2, m, f"EG2M{m}P0{i}", abort) != Result.NoError:
                    self.rc.message(
                        f"Авария: не удалось выйти из станка M{m}", 'error')
                return Result.Error
        return Result.NoError

    # ── обдув патрона ───────────────────────────────────────────────────────

    def chuck_air_blast(self, m: int, abort=None) -> Result:
        """ChuckAirBlast(M): обдув патрона круговым проходом."""
        if not self.require_outside():
            return Result.Error
        if not self.rc.execute_trajectory_sync(
                self.traj(f"tBGM{m}P020_To_BAM{m}P015"), abort):
            return Result.Error
        if not self.rc.execute_trajectory_sync(
                self.traj(f"tBAM{m}P015_To_EAM{m}P000"), abort):
            return Result.Error
        self.rc.io.set_do(DO.M_AirSpray, True)
        for step in (10, 20, 30, 40):
            if not self.rc.execute_trajectory_sync(
                    self.traj(f"tEAM{m}P000_To_EAM{m}P0{step}_S"), abort):
                self.rc.io.set_do(DO.M_AirSpray, False)
                return Result.Error
            if self.machines[m].check_machine_state() != Result.NoError:
                self.rc.io.set_do(DO.M_AirSpray, False)
                self.machines[m].lamp_alarm(True)
                return Result.Error
        self.rc.io.set_do(DO.M_AirSpray, False)
        if not self.rc.execute_trajectory_sync(
                self.traj(f"tEAM{m}P000_To_BAM{m}P015"), abort):
            return Result.Error
        if not self.rc.execute_trajectory_sync(
                self.traj(f"tBAM{m}P015_To_BAM{m}P010"), abort):
            return Result.Error
        return Result.NoError

    # ── паллет ───────────────────────────────────────────────────────────────

    def pick_workpiece(self, m: int, flags: CycleFlags, abort=None) -> Result:
        """PickWorkpiece(M): взять заготовку с паллета для станка M.
        Смена полки (верх->середина->низ) выполняется,
        когда все её ячейки получили готовые детали обратно.
        """
        if not self.require_outside():
            return Result.Error
        flags.picked[m] = False
        if not flags.g1_is_empty:
            # Деталь уже в гриппере (например, после СТОПа между pick и load)
            return Result.NoError
        if not move_to_named_point_sync(
                self.rc, "BG1IntP010",
                'joint', abort):
            return Result.Error

        self.pallet.gripper(1, False)
        self.pallet.gripper(2, False)

        if self.pallet.prepare_for_pick(abort) != Result.NoError:
            return Result.Error
        if not move_to_named_point_sync(
                self.rc, "BG1IntP010",
                'joint', abort):
            return Result.Error
        # addr = self.pallet.next_raw_cell() # commissioning

        # addr = CellAddr(1, 0, 3) # commissioning
        print('self.shelf, self.col, self.row', self.shelf, self.col, self.row)
        addr = CellAddr(self.shelf, self.col, self.row) # commissioning
        if addr is None:
            if not self.pallet.has_raw_workpiece():
                flags.last_workpiece[m] = True
            return Result.NoError
        self.gui.info(f"M{m}: берем заготовку {addr} ({addr.global_index})")
        print(f"M{m}: берем заготовку {addr} ({addr.global_index})")
        if self.pallet.depalletizing(addr, machine=m, abort=abort) != Result.NoError:
            return Result.Error
        flags.pick_addr[m] = addr
        flags.g1_is_empty = False
        flags.picked[m] = True
        if not self.pallet.has_raw_workpiece():
            flags.last_workpiece[m] = True
        self.gui.info(f"M{m}: заготовка {addr} ({addr.global_index}) в G1")
        print(f"M{m}: заготовка {addr} ({addr.global_index}) в G1")
        return Result.NoError

    def place_part_on_table(self, m: int, flags: CycleFlags,
                            abort=None) -> Result:
        """PlacePartOnTable(M): положить готовую деталь на паллет."""
        if not self.require_outside():
            return Result.Error
        addr = flags.place_addr[m]
        if addr is None:
            self.gui.error(f"M{m}: нет place_addr для укладки")
            return Result.Error
        self.gui.info(f"M{m}: укладка {addr} ({addr.global_index})")
        if not self.rc.execute_trajectory_sync(
                self.traj('tBGIntP010_To_BG2IntP010'), abort):
            return Result.Error
        if self.pallet.palletizing(addr, machine=m, abort=abort) != Result.NoError:
            return Result.Error
        flags.place_addr[m] = None
        self.gui.info(f"M{m}: уложено {addr} ({addr.global_index})")
        if not self.rc.execute_trajectory_sync(
                self.traj('tBG2IntP010_To_BGIntP010'), abort):
            return Result.Error
        return Result.NoError

    # ── станочные операции ───────────────────────────────────────────────────

    def load_workpiece(self, m: int, flags: CycleFlags, abort=None) -> Result:
        """LoadWorkpiece(M): загрузка заготовки в станок, старт обработки."""
        if flags.g1_is_empty:
            # «Если гриппер1 пуст — выходим из функции без ошибки»
            return Result.NoError
        if flags.pick_addr[m] is None:
            self.gui.error(f"M{m}: нет pick_addr для загрузки")
            return Result.Error

        addr = flags.pick_addr[m]
        self.gui.info(f"M{m}: установка {addr} ({addr.global_index}) в станок")
        if self.machines[m].wait_for_door_open(abort) != Result.NoError:
            return Result.Error
        # if self.machines[m].wait_for_chuck_relax(1, False, abort) != Result.NoError: # commissioning
        #     return Result.Error
        if self.machines[m].check_machine_state() != Result.NoError:
            return Result.Error
        if self.in_machine_g1(m, abort) != Result.NoError:
            return Result.Error

        # Разжатие гриппера 1 у патрона, установка флага
        self.rc.io.gripper_do(1, True)
        flags.g1_is_empty = True
        if self.exit_machine(1, m, f"EG1M{m}P040", abort) != Result.NoError:
            return Result.Error
        # if self.machines[m].wait_for_chuck_clamp(1, abort) != Result.NoError: # commissioning
        #     return Result.Error
        if not self.move_to_safe(m, abort):
            return Result.Error
        # if self.machines[m].wait_for_door_close(abort) != Result.NoError: # commissioning
        #     return Result.Error
        if self.machines[m].start_cnc(abort) != Result.NoError:
            return Result.Error
        flags.machine_addr[m] = flags.pick_addr[m]
        flags.is_machine_load[m] = True
        self.gui.info(f"M{m}: установлено {flags.machine_addr[m]} ({flags.machine_addr[m].global_index})"
                      f", обработка запущена")
        if not self.move_to_g_int(m, abort):
            return Result.Error
        return Result.NoError

    def unload_part(self, m: int, flags: CycleFlags, abort=None) -> Result:
        """UnloadPart(M): выгрузка готовой детали из станка."""
        if flags.machine_addr[m] is None:
            self.gui.error(f"M{m}: нет machine_addr для выгрузки")
            return Result.Error
        self.gui.info(f"M{m}: выгрузка {flags.machine_addr[m]} ({flags.machine_addr[m].global_index})")
                      # self.cell_state_name(flags.machine_addr[m]))

        # if self.machines[m].wait_for_door_open(abort) != Result.NoError:
        #     return Result.Error
        if self.chuck_air_blast(m, abort) != Result.NoError: # После обдува можно не возвращаться на исходную, а сразу забрать деталь?
            return Result.Error
        if not self.move_to_safe(m, abort):
            return Result.Error
        if not self.rc.execute_trajectory_sync(
                self.traj(f"tBGM{m}P020_To_BG2M{m}P010"), abort):
            return Result.Error
        if self.in_machine_g2(m, abort) != Result.NoError:
            return Result.Error
        if self.machines[m].check_machine_state() != Result.NoError:
            if self.exit_machine(2, m, f"EG2M{m}P020", abort) != Result.NoError:
                self.rc.message(
                    f"Авария: не удалось выйти из станка M{m}", 'error')
            return Result.Error

        # Захват детали гриппером 2
        # if self.grippers[2].clamp(abort) != Result.NoError: # commissioning
        #     if self.exit_machine(2, m, f"EG2M{m}P020", abort) != Result.NoError:
        #         self.rc.message(
        #             f"Авария: не удалось выйти из станка M{m}", 'error')
        if self.machines[m].wait_for_chuck_relax(2, True, abort) != Result.NoError:
            return Result.Error
        if self.exit_machine(2, m, f"EG2M{m}P020", abort) != Result.NoError:
            return Result.Error

        loaded_addr = flags.machine_addr[m]
        if loaded_addr is None:
            self.gui.error("M{m}: machine_addr исчез после выгрузки")
            return Result.Error
        flags.is_machine_load[m] = False
        flags.place_addr[m] = loaded_addr
        flags.machine_addr[m] = None
        self.gui.info(f"M{m}: выгружено {loaded_addr} ({loaded_addr.global_index})")
        if not self.move_to_safe(m, abort):
            return Result.Error
        if self.chuck_air_blast(m, abort) != Result.NoError:
            return Result.Error
        return Result.NoError

    def error_reset(self, m: int, flags: CycleFlags, abort=None) -> None:
        """ErrorReset(M): при ошибке — сброс гриппера 1, возврат в исходную."""
        if flags.m_state[m] != MachineState.Error:
            return
        if not self.require_outside():
            return
        if self.rc.execute_trajectory_sync(
                self.traj('tBGIntP010_To_BG1IntP010'), abort):
            self.rc.io.gripper_do(1, False)
            self.rc.execute_trajectory_sync(
                self.traj('tBG1IntP010_To_BGIntP010'), abort)
        flags.m_state[m] = MachineState.NotActive
