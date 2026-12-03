"""Конфигурация паллета-полок (паллетирование).

Паллет — стол с тремя выдвижными полками (верх, середина, низ). На каждой
полке один слой 4 x 2 = 8 ячеек. Полки выдвигаются роботом крючком (без
участия гриппера) до срабатывания концевика DI.S*_Open. Порядок работы:
верх -> середина -> низ.

ВСЕ геометрические и кинематические параметры — заглушки None. Заполняются
после обучения точек и прозвонки концевиков; код править не требуется.

Новые файлы паллетирования:
- pallet_cfg.py   — этот файл (параметры);
- shelf_io.py     — соответствие полок и входов DI.S*_Open;
- shelf_motion.py — движение к ячейкам и выдвижение крючком (guarded jog);
- pallet_errors.py— перечисление ошибок паллета;
- pallet_manager.py — модель полок/ячеек и логика паллетирования.
"""

# Порядок полок: верх -> середина -> низ.
# Верх = DI.S1_Open (18), середина = DI.S2_Open (19), низ = DI.S3_Open (20).
SHELF_ORDER = [1, 2, 3]

ROWS = 2   # число рядов ячеек на полке (вдоль +Y)
COLS = 4   # число столбцов ячеек на полке (вдоль +X)

PALLET_CFG = {
    "shelves": list(SHELF_ORDER),
    "rows": ROWS,
    "cols": COLS,

    # Имя точки в points.json. Заглушка.
    "first": "first", # обученная точка ячейки (row=0, col=0) верхней полки
    "second": "second", # обученная точка ячейки (row=1, col=0) верхней полки
    "third": "third", # обученная точка ячейки (row=0, col=4) верхней полки

    # Шаги сетки между ячейками, м.
    "pitch_x": None,   # вдоль +X, 4 ячейки
    "pitch_y": None,   # вдоль +Y, 2 ячейки

    # Вертикальное смещение каждой полки относительно origin_point, м
    # (насколько полка ниже/выше базовой). Заглушки.
    "shelf_dz": {1: 0.0, 2: -0.25, 3: -0.50},

    # Высоты относительно позы ячейки, м
    "cell_approach_dx": 0.00735,  # x подхода/отхода над ячейкой
    "cell_approach_dy": 0.00408,  # y подхода/отхода над ячейкой
    "cell_approach_dz": 0.15,  # высота подхода/отхода над ячейкой
    "cell_dwell_dz": 0.0,      # рабочая высота (0 => поза ячейки)

    "cell_mid_dz" : 0.00975,
    "z_koeff" : -0.008,

    # Скорости перемещения к ячейкам паллета (м/с, м/с^2, м).
    "cell_speed": 0.1,
    "cell_accel": 0.1,
    "cell_blend": 0.0,

    # Выдвижение полки крючком: ось/направление/таймаут
    "pull_axis": 'X',         # 'X' | 'Y' | 'Z' | 'Rx' | 'Ry' | 'Rz'
    "pull_dir": '-',          # '+' | '-'
    "pull_timeout_sec": 10.0,  # сек
    # задвижение полки крючком: ось/направление/таймаут
    "push_axis": 'X',         # 'X' | 'Y' | 'Z' | 'Rx' | 'Ry' | 'Rz'
    "push_dir": '+',          # '+' | '-'
    "push_timeout_sec": 10.0,  # сек

    # Обученные точки крючка на каждую полку (имена точек points.json).
    # approach — безопасный подъезд, after_approach - после подъезда, before_engage - зацепом, engage — зацеп,
    # shelf_out - полка выдвинута, engage_out — после вытягивания, retreat — отход после вытягивания
    "hook": {
        1: {"approach": "approach_1", "after_approach": "after_approach_1", "before_engage": "before_engage_1",
            "engage": "engage_1", "shelf_out": "shelf_out_1", "engage_out": "engage_out_1", "retreat": "retreat_1"},
        2: {"approach": "approach_2", "after_approach": "after_approach_2", "before_engage": "before_engage_2",
            "engage": "engage_2", "shelf_out": "shelf_out_2", "engage_out": "engage_out_2", "retreat": "retreat_2"},
        3: {"approach": "approach_3", "after_approach": "after_approach_3", "before_engage": "before_engage_3",
            "engage": "engage_3", "shelf_out": "shelf_out_3", "engage_out": "engage_out_3", "retreat": "retreat_3"},
    },
    # approach — безопасный подъезд, engage — зацеп, retreat — отход после задвижения
    "hook_push": {
        1: {"approach": "approach_push_1", "engage": "engage_push_1", "retreat": "retreat_push_1"},
        2: {"approach": "approach_push_2", "engage": "engage_push_2", "retreat": "retreat_push_2"},
        3: {"approach": "approach_push_3", "engage": "engage_push_3", "retreat": "retreat_push_3"},
    },

    # Строгий режим:
    #   False (заглушка) — отсутствие параметров/точек лишь логируется,
    #     движение по паллету пропускается (для SIM и пусконаладки);
    #   True — отсутствие любых параметров/точек = ошибка цикла.
    "strict": True,
}
