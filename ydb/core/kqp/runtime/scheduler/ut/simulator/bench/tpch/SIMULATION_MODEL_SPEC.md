# Спецификация и аудит симуляционной модели TPC-H для KQP Compute Scheduler

Этот документ детально фиксирует математическую и программную модель, используемую в симуляторе TPC-H ([profile.py](file:///home/kz/g/ydb/memory-model/ydb/core/kqp/runtime/scheduler/ut/simulator/bench/tpch/profile.py), [resources.py](file:///home/kz/g/ydb/memory-model/ydb/core/kqp/runtime/scheduler/ut/simulator/bench/tpch/resources.py), [operators.py](file:///home/kz/g/ydb/memory-model/ydb/core/kqp/runtime/scheduler/ut/simulator/bench/tpch/operators.py), [simulation.py](file:///home/kz/g/ydb/memory-model/ydb/core/kqp/runtime/scheduler/ut/simulator/bench/tpch/simulation.py)) и в стенде сравнительных сценариев ([showcase.py](file:///home/kz/g/ydb/memory-model/ydb/core/kqp/runtime/scheduler/ut/simulator/bench/tpch/showcase.py)), сопоставляя каждую формулу и константу с реальным C++-кодом YDB/KQP/DQ.

Цель документа — **доказать отсутствие нереалистичных («фантастических») допущений** в симуляции и заранее отделить свойства самого **алгоритма планирования памяти (`TComputeScheduler` + `TSchedulableMemory`)** от ограничений текущей C++-реализации операторов MKQL/DQ, страничного аллокатора и квотирования тасков, которые могут проявиться на живом кластере.

---

## 1. Главный принцип стенда: что реально исполняется, а что моделируется

Главное свойство стенда — **тестируемый планировщик памяти в нём НЕ переписан на Python и НЕ замокан**. Python-движок управляет только виртуальными часами, потоками данных между стадиями и моделями операторов/диска, а на каждый запрос памяти, возврат памяти, проверку доступности (`GetAvailability`) и пересчёт долей (`UpdateFairShare`) вызывает **реальный скомпилированный C++-код ветки** через `ctypes` (`libsimulator_api.so`).

```mermaid
flowchart LR
    subgraph Traces["Реальные профили YDB (SF1 / SF5 / SF50)"]
        DIAG["ydb sql --stats full + 250ms Solomon counters"] --> CAP["capture.py"]
        CAP --> JSON["sf50.json (178 стадий, 778 тасков, 3016 каналов)"]
    end

    subgraph PySim["Python дискретно-потоковый движок (dt = 100 мс)"]
        JSON --> PROF["profile.py (Plan / Stage / Channel)"]
        PROF --> SIM["simulation.py + showcase.py (Task, Pipe, Disk 20 GiB, 32 CPU)"]
        SIM <--> OP["operators.py / TieredOperator (REACTIVE / CPP_PATCH / FULL_MODEL)"]
    end

    subgraph RealCPP["Реальный C++ код YDB (libsimulator_api.so)"]
        SIM -- "ctypes: query, demand, mem, free, avail, update" --> API["simulator.h (TSimulator)"]
        API --> SCHED["TComputeScheduler (snapshot.cpp + dynamic.cpp)"]
        API --> SMEM["TSchedulableMemory (kqp_schedulable_memory.cpp)"]
    end
```

### Сводная таблица: реальный код vs модель

| Подсистема | Как реализована в симуляции | Источник параметров / кода |
|---|---|---|
| **Дерево планировщика, Water-Filling, резерв 20%, Cold-Start, `PendingOptionalDemand`** | **100% реальный C++-код YDB** (`libsimulator_api.so` через [engine.py](file:///home/kz/g/ydb/memory-model/ydb/core/kqp/runtime/scheduler/ut/simulator/bench/engine.py) и [simulator.h](file:///home/kz/g/ydb/memory-model/ydb/core/kqp/runtime/scheduler/ut/simulator/simulator.h)) | [snapshot.cpp](file:///home/kz/g/ydb/memory-model/ydb/core/kqp/runtime/scheduler/tree/snapshot.cpp), [dynamic.cpp](file:///home/kz/g/ydb/memory-model/ydb/core/kqp/runtime/scheduler/tree/dynamic.cpp) |
| **Горячий путь допуска памяти (`TryIncreaseUsage`, `GetAvailability`, `AcquireDemand`)** | **100% реальный C++-код YDB** (`TSchedulableMemory` в том же DSO) | [kqp_schedulable_memory.cpp](file:///home/kz/g/ydb/memory-model/ydb/core/kqp/runtime/scheduler/kqp_schedulable_memory.cpp#L86-L287) |
| **База сравнения `26-4-1 (RM / static pool limits)`** | Точная формула `TMemoryResource` + статических лимитов пула (`80%` порог для `optional`, `100%` для `mandatory`, FCFS внутри пула и узла) | [showcase.py](file:///home/kz/g/ydb/memory-model/ydb/core/kqp/runtime/scheduler/ut/simulator/bench/tpch/showcase.py#L180-L240), эквивалент [kqp_rm_service.cpp](file:///home/kz/g/ydb/memory-model/ydb/core/kqp/rm_service/kqp_rm_service.cpp#L404-L445) |
| **Графы запросов TPC-H Q1..Q22, числа тасков, типы связей, байты/строки, времена стадий** | Сняты с **реального одиночного узла YDB** (`32 CPU`, `256` партиций колоночных таблиц на SF50) без синтетических графов | [capture.py](file:///home/kz/g/ydb/memory-model/ydb/core/kqp/runtime/scheduler/ut/simulator/bench/tpch/capture.py), [sf50.json](file:///home/kz/g/ydb/memory-model/ydb/core/kqp/runtime/scheduler/ut/simulator/bench/tpch/sf50.json), [measurements.md](file:///home/kz/g/ydb/memory-model/ydb/core/kqp/runtime/scheduler/ut/simulator/bench/tpch/measurements.md) |
| **Квоты старта тасков, кванты аллокаций, число бакетов** | Точные дефолты из `table_service_config.proto` и `dq_join_common.h`: старт `1 MiB`, `M+E = 30 MiB` (тяжёлый) / `1 MiB` (лёгкий), шаг `1 MiB`, `64` бакета | [table_service_config.proto](file:///home/kz/g/ydb/memory-model/ydb/core/protos/table_service_config.proto#L32-L58), [table_service_config.proto#L614](file:///home/kz/g/ydb/memory-model/ydb/core/protos/table_service_config.proto#L614) |
| **Поведение операторов (`Join`, `Aggregate`, `Sort`, `Stream`), каналы, CPU и диск спиллинга** | Детерминированная потоковая модель с шагом $\Delta t = 0.1\text{ с}$, откалиброванная на одиночных и парных прогонах SF1/SF5/SF50 | [operators.py](file:///home/kz/g/ydb/memory-model/ydb/core/kqp/runtime/scheduler/ut/simulator/bench/tpch/operators.py), [simulation.py](file:///home/kz/g/ydb/memory-model/ydb/core/kqp/runtime/scheduler/ut/simulator/bench/tpch/simulation.py), [resources.py](file:///home/kz/g/ydb/memory-model/ydb/core/kqp/runtime/scheduler/ut/simulator/bench/tpch/resources.py) |

---

## 2. Откуда берутся профили запросов и как проверена их точность

### 2.1. Снятие реальных физических планов ([capture.py](file:///home/kz/g/ydb/memory-model/ydb/core/kqp/runtime/scheduler/ut/simulator/bench/tpch/capture.py))
Для всех 22 запросов TPC-H на реальном узле YDB (`32 CPU`, `EnableTaskAwareMemoryAvailability=false`, `EnableOperatorMemoryQuota=false`, лимит спиллинга `20 GiB`, на SF50 — `24 GiB` query memory при снятии базового профиля и `14.4 GiB` при контрольной проверке) были сохранены полные планы `--stats full` и временные ряды `pool_prod_MemoryUsage` с шагом `250 мс`:

1. **Топология и фазы (`phase`)**: реальные `PlanNodeId`, `PhysicalStageId`, количество тасков `Tasks`, цепочки операторов внутри стадии (`TableFullScan`, `InnerJoin (BlockHash)`, `InnerJoin (ScalarHash)`, `Aggregate:Intermediate`, `Aggregate:Final`, `WideSort` и т.д.) и входные каналы (`Broadcast`, `HashShuffle`, `Map`, `Merge`, `UnionAll`), включая разрешение CTE/precompute в фазы исполнения по эпохам `BaseTimeMs` ([capture.py](file:///home/kz/g/ydb/memory-model/ydb/core/kqp/runtime/scheduler/ut/simulator/bench/tpch/capture.py#L56-L155)).
2. **Чистое время обслуживания без двойного счёта ожиданий (`service_ms = [pack, index, main, emit]`)**:
   - Из длительности стадии явно вычитается `WaitOutputTimeUs` ([capture.py](file:///home/kz/g/ydb/memory-model/ydb/core/kqp/runtime/scheduler/ut/simulator/bench/tpch/capture.py#L99-L109)), чтобы простой скана под backpressure нижестоящего join не превращался в ложную CPU/IO-работу.
   - В симуляторе нет «проигрывания записанной кривой RAM по таймстемпам»: память оператора в каждый момент времени является функцией **фактически обработанной доли входных данных (`progress`)** и текущих решений аллокатора/спиллинга.
3. **Исключение Q21 на SF50**: полный Q21 на SF50 исчерпывает `20 GiB` диска спиллинга на ~417-й секунде (у упавшего запроса YDB не пишет финальный план), поэтому граф и скорости Q21 сняты на 10%-м префиксе ключей `l_orderkey <= 30000000` / `o_orderkey <= 30000000` и отмасштабированы по факту: симулятор воспроизводит тот же `disk_full` на 444-й секунде ([measurements.md](file:///home/kz/g/ydb/memory-model/ydb/core/kqp/runtime/scheduler/ut/simulator/bench/tpch/measurements.md#L39-L50)). Во всех хаотических сценариях `MC1` Q21 исключён (`ALL_21_QUERIES`), чтобы он не забивал диск в одиночку независимо от планировщика.

### 2.2. Восстановление нецензурированного состояния и объёмов спиллинга ([profile.py](file:///home/kz/g/ydb/memory-model/ydb/core/kqp/runtime/scheduler/ut/simulator/bench/tpch/profile.py))
В калибровочном прогоне на `24 GiB` три запроса (`Q4`, `Q13`, `Q21`) уже задевали жёлтую зону (`80%` от `24 GiB` = `19.2 GiB`) и частично спиллили, поэтому их наблюдаемый `MaxMemoryUsage` цензурирован сверху порогом спиллинга. Чтобы знать, сколько памяти стадия заняла бы *без* спиллинга (и сколько она должна спиллить при любом другом бюджете — например `14.4 GiB` или `4.8 GiB` квоты), [profile.py](file:///home/kz/g/ydb/memory-model/ydb/core/kqp/runtime/scheduler/ut/simulator/bench/tpch/profile.py#L121-L153) восстанавливает полный объём состояния стадии `state`:

$$\text{peak}_{\text{uncensored}} = \text{peak}_{\text{raw}} + \alpha_q \cdot \text{compute\_spill}_{\text{raw}}, \quad \alpha_q = \begin{cases} 1.8, & q = 4 \\ 1.5, & q = 21 \\ 1.0, & \text{иначе (в т.ч. } q = 13\text{)} \end{cases}$$

Коэффициент $\alpha > 1$ отражает реальное устройство `THybridHashJoin`: бакет, вытесненный на диск до постройки `TNeumannJoinTable`, экономит в RAM не только сырые упакованные страницы (`TPackResult`), но и хеш-таблицу слотов/смещений, которая была бы построена поверх них в фазе `BuildingInMemoryTable`.

Остальные параметры стадии вычисляются строго детерминированно ([profile.py](file:///home/kz/g/ydb/memory-model/ydb/core/kqp/runtime/scheduler/ut/simulator/bench/tpch/profile.py#L134-L195)):
- **Упакованные кортежи до постройки индекса**: $\text{packed} = \min\bigl(0.92 \cdot \text{state},\ \text{build\_bytes} \cdot \text{packing}\bigr)$, где `packing` измерен по наклону `MemoryUsageMB / Pop.Bytes` на интервале $20\%..85\%$ чтения `Broadcast`-входа (фоллбэк `1.4`).
- **Удерживаемое во время `Probing` состояние (`resident`)**: медиана `MemoryUsageMB` на интервале $20\%..80\%$ выдачи результата (важно для запросов вроде `Q16`, где временный буфер постройки заметно больше самой хеш-таблицы).
- **Объём записи на диск при 100% внешнем исполнении**:
  - Для `join`: $\text{spill\_build} = 1.32 \cdot \text{build\_bytes}$ (накладные расходы сериализации `TPackResult`), $\text{spill\_probe} = \text{probe\_bytes}$ (при вытеснении доли $e \in [0, 1]$ бакетов на диск уходит та же доля $e$ потока `probe`!).
  - Для `aggregate` / `sort`: $\text{spill\_build} = \text{probe\_bytes}$, $\text{spill\_probe} = 0$.
- **Перекос ключей между параллельными тасками стадии (`skew`)**: из реального отношения $\max_i \text{task\_peak}_i \cdot N / \sum_i \text{task\_peak}_i - 1$, ограниченный сверху $0.45$; таску с номером $l \in \{0, \dots, N-1\}$ достаётся вес $w_l = \frac{1}{N}\bigl(1 + \text{skew} \cdot (\frac{2l}{N-1} - 1)\bigr)$ ([operators.py](file:///home/kz/g/ydb/memory-model/ydb/core/kqp/runtime/scheduler/ut/simulator/bench/tpch/operators.py#L54-L60)).

### 2.3. Вневыборочная проверка модели на целевом бюджете `14.4 GiB`
Точность именно этой реконструкции проверена на **отдельных реальных прогонах SF50 при целевом лимите `14.4 GiB`** ([measurements.md](file:///home/kz/g/ydb/memory-model/ydb/core/kqp/runtime/scheduler/ut/simulator/bench/tpch/measurements.md#L76-L92)) — без переподгонки `sf50.json` (который был снят на `24 GiB`):

| Запрос | Реальное время / Модель (с) | Реальный пик / Модель (MiB) | Реальный compute spill / Модель (MiB) |
|---|---:|---:|---:|
| **Q3** | `49.52` / `51.0` | `2763` / `2648` | `0` / `0` |
| **Q4** | `54.24` / `50.3` | `12009` / `11832` | `7154` / `7073` |
| **Q9** | `104.72` / `118.0` | `10595` / `10950` | `0` / `0` |
| **Q10** | `141.91` / `145.1` | `11687` / `11855` | `3804` / `3827` |
| **Q13** | `70.65` / `78.7` | `11808` / `11909` | `14954` / `15001` |
| **Q16** | `14.51` / `14.0` | `3526` / `3451` | `0` / `0` |
| **Q18** | `30.38` / `30.4` | `4907` / `5582` | `0` / `0` |
| **Q22** | `44.15` / `46.7` | `11816` / `11889` | `2675` / `3124` |

Медианная ошибка на `14.4 GiB`: **4.65% по времени**, **1.80% по пику памяти**, **8 из 8 совпадений факта спиллинга**, а объём спиллинга `Q4`, `Q10` и `Q13` попадает в реальность с точностью **0.3%–1.1%**.

### 2.4. Какие реальные C++-операторы стоят за всеми тяжёлыми стадиями SF50
Прямая выгрузка всех стадий с пиком `> 500 MiB` по всем 22 запросам из [sf50.json](file:///home/kz/g/ydb/memory-model/ydb/core/kqp/runtime/scheduler/ut/simulator/bench/tpch/sf50.json) показывает фундаментальный факт:
- Все крупные join-стадии (`Q3 S5 2.6G`, `Q4 S9 19.8G`, `Q5 S21 4.6G`, `Q7 S20 17.9G`, `Q9 S23/S21/S17 6.4G+3.5G+2.7G`, `Q10 S11/S15 14.7G+3.2G`, `Q13 S7 19.7G+10.8G spill`, `Q14 S7 2.15G`, `Q16 S5 5.4G`, `Q19 S7 6.0G`, `Q20 S9 12.5G`, `Q22 S12 17.4G`) исполняются операторами `InnerJoin / LeftJoin / LeftSemiJoin / LeftOnlyJoin` в вариантах `BlockHash` ([dq_block_hash_join.cpp](file:///home/kz/g/ydb/memory-model/ydb/library/yql/dq/comp_nodes/dq_block_hash_join.cpp)) или `ScalarHash` ([dq_scalar_hash_join.cpp](file:///home/kz/g/ydb/memory-model/ydb/library/yql/dq/comp_nodes/dq_scalar_hash_join.cpp)), которые **оба являются обёртками над одним и тем же шаблонным классом `THybridHashJoin`** в [dq_join_common.h](file:///home/kz/g/ydb/memory-model/ydb/library/yql/dq/comp_nodes/dq_join_common.h)!
- Все крупные стадии агрегации (`Q4 S7 4.2G`, `Q16 S9 1.4G`, `Q18 S9 5.4G`, `Q20 S5 1.9G`) исполняются `DqHashCombine` / `DqHashAggregate` на базе единого класса `TBaseAggregationState` в [dq_hash_combine.cpp](file:///home/kz/g/ydb/memory-model/ydb/library/yql/dq/comp_nodes/dq_hash_combine.cpp)!

Именно поэтому наш C++-патч (`2547855229b`) в этих двух классах + `TDqMemoryQuota` покрывает **100% тяжёлых операторов** всех сценариев `S1`–`S5` и `MC1`–`MC4` (кроме единственной стадии `WideSort` `2.7G` в `Q20 S13` в случайной выборке `MC1`).

---

## 3. Модель машины, времени, каналов, CPU и диска спиллинга

Конфигурация машины в [showcase.py](file:///home/kz/g/ydb/memory-model/ydb/core/kqp/runtime/scheduler/ut/simulator/bench/tpch/showcase.py#L371-L376) повторяет целевой стенд:
- `cores = 32`
- `ram = round(14.4 * GiB) = 15,461,882,266 байт`
- `reserve_pct = 20%` (соответствует `SpillingPercent = 80`: `11.52 GiB` эластичный потолок, `2.88 GiB` mandatory-резерв)
- `disk = 20 * GiB = 21,474,836,480 байт`
- `bandwidth = 2048 MiB/s` (общая полоса чтения+записи спиллинга)
- `channel = 8 MiB` (буфер одного межтаскового канала `Pipe`)
- `tick = 0.5 с` (штатный период фонового снапшота `UpdateFairShare()` в `TKqpComputeSchedulerService`)
- `step = 0.1 с` (квант интегрирования конвейера $\Delta t$)

На каждом шаге $t = k \cdot \Delta t$ цикл [run_mix](file:///home/kz/g/ydb/memory-model/ydb/core/kqp/runtime/scheduler/ut/simulator/bench/tpch/showcase.py#L287-L355) (и базовый [simulate](file:///home/kz/g/ydb/memory-model/ydb/core/kqp/runtime/scheduler/ut/simulator/bench/tpch/simulation.py#L238-L320)) выполняет 5 детерминированных фаз:

1. **Продвижение часов и снапшота планировщика (`memory.advance(now)`)**:
   - В C++ `TManualTimeProvider` выставляется $t$ в микросекундах; каждые `0.5 с` вызывается реальный `Scheduler.UpdateFairShare()`.
2. **Продвижение диска спиллинга (`disk.advance()`)**:
   - Бюджет байт за шаг $B = \Delta t \cdot \text{bandwidth} = 204.8\text{ MiB}$ делится по принципу **Processor Sharing** между всеми активными FIFO-потоками `Stream` (с перераспределением остатка коротких операций в том же шаге, [resources.py](file:///home/kz/g/ydb/memory-model/ydb/core/kqp/runtime/scheduler/ut/simulator/bench/tpch/resources.py#L105-L125)).
   - **Учёт места на диске (`20 GiB`) строгий**: запись `Stream.write(size)` *мгновенно* увеличивает `disk.used` и ставит байты в очередь I/O `pending` (таск блокируется по `io.pending > 0`, пока запись физически не прокачается через диск!). Если `disk.used + size > 20 GiB`, выбрасывается `Exhausted("disk_full")` **только у текущего запроса**; в `job.finish()` его открытые потоки удаляются, освобождая его блобы на диске и его квоту памяти (точно как локальная ошибка `NoSpaceErrors` в `CreateDqLocalFileSpillingService`). Записанные блобы удерживают место на диске до тех пор, пока запрос в фазе `phase == 3` реально не прочитает их обратно через ту же полосу диска (`stream.reading = True`, `disk.used -= amount`).
3. **Старт фазы запроса и учёт стартовой памяти (`start_phase`)**:
   - Запрос становится активным в $t \ge \text{at} + \text{compile\_s}$.
   - Все таски текущей фазы (`Job.phase`) стартуют с начальной квотой `1 MiB` на таск (`MkqlLightProgramMemoryLimit = 1 MiB` при дефолтном `EnableSmallComputeMemoryAllocations = true`) и регистрируют в планировщике стартовый `InitialMemoryDemand` (`M + E`): `30 MiB` на каждый `join/aggregate/sort` таск и `1 MiB` на каждый `stream` таск ([showcase.py](file:///home/kz/g/ydb/memory-model/ydb/core/kqp/runtime/scheduler/ut/simulator/bench/tpch/showcase.py#L249-L257)), после чего `handoff_demand` атомарно переносит его из `InitialMemory` в рабочий `TSchedulableMemory` запроса через `AcquireDemand` — в точности повторяя протокол [kqp_query_control_plane.cpp](file:///home/kz/g/ydb/memory-model/ydb/core/kqp/node_service/kqp_query_control_plane.cpp#L317-L320).
4. **Конвейер каналов `Pipe`, конкуренция сканов и Processor Sharing 32 CPU**:
   - Каждый таск проходит фазы: `0` (чтение `Broadcast`-входов и упаковка build-кортежей) $\to$ `1` (постройка хеш-индекса в памяти) $\to$ `2` (основной `Probe` / `Scan` / `Aggregate`) $\to$ `3` (`Drain` / чтение спилла с диска и CPU-реплей со скоростью `replay_rate = 420 MiB/CPU-s`). Для стадий без `Broadcast`-входов исполнение начинается сразу с фазы `2`.
   - Каналы `Pipe` имеют буфер до `8 MiB`; невычитанный остаток буферов `sum(pipe.buffer())` аллоцируется как mandatory-память запроса (`channel_oom` при отказе). Если у источника `fanout > 1` (общий CTE с быстрой и медленной веткой), переполнение свыше `8 MiB` спиллится в канальный `Stream` (`channel_write`).
   - Если несколько запросов одновременно сканируют **одну и ту же таблицу** в фазе `2`, скорость скана масштабируется как $\min(1,\ \text{scan\_slots} / K_{\text{table}})$ при $\text{scan\_slots} = 2$, а если скан сшит с join (`family == "join"`) и конкурирует с прямым стриминговым сканом той же таблицы (`family == "stream"`), его доля ограничивается `fused_scan_share = 0.2` (эмпирический эффект из парных прогонов `orders` в [measurements.md](file:///home/kz/g/ydb/memory-model/ydb/core/kqp/runtime/scheduler/ut/simulator/bench/tpch/measurements.md#L94-L106)).
   - Суммарный запрос CPU готовых тасков сжимается коэффициентом $\text{scale} = 32 / \max(32, \sum \text{cpu}_i)$ — **одинаково для `26-4-1` и `Branch`** (CPU-троттлинг пулов намеренно не вмешивается, чтобы изолировать чистый эффект модели памяти). Порядок обхода готовых тасков циклически сдвигается на каждом шаге (`offset = step % len(ready)`), чтобы ни один запрос не получал систематического преимущества или штрафа из-за номера в списке.

---

## 4. Два сравниваемых механизма управления памятью

### 4.1. `26-4-1` (`allocator = "rm"`, с опциональными статическими `pool_limits`)
В `stable-26-4-1` (включая бэкпорт `#55282` статических лимитов пулов) **нет per-query долей памяти и нет распределения памяти между пулами по спросу**: внутри пула у всех запросов `MemoryFairShare = Infinity()`. Это в точности описывается классом [ShowcaseMemory](file:///home/kz/g/ydb/memory-model/ydb/core/kqp/runtime/scheduler/ut/simulator/bench/tpch/showcase.py#L204-L227) при `allocator="rm"`:

$$\text{avail}_{\text{RM}}(j) = \min\Bigl(\lfloor 0.8 \cdot M_{\text{node}} \rfloor - U_{\text{node}},\ \lfloor 0.8 \cdot L_{p(j)} \rfloor - U_{p(j)}\Bigr)$$

- Запрос на рост с `optional = True` удовлетворяется тогда и только тогда, когда $\Delta \le \text{avail}_{\text{RM}}(j)$.
- Запрос с `optional = False` (mandatory: старт тасков, каналы, non-spillable операторы, а также **все** аллокации `REACTIVE`-операторов, которые в продакшене идут через `AllocateQuota(..., isOptional=false)` до срабатывания жёлтой зоны!) удовлетворяется, пока $U_{\text{node}} + \Delta \le M_{\text{node}}$ и $U_{p(j)} + \Delta \le L_{p(j)}$.

Отсюда напрямую следуют две системные болезни `26-4-1`:
1. **Внутри одного пула действует чистый FCFS (кто первый встал — того и память)**: ранние запросы легально забирают все `11.52 GiB` до жёлтой зоны и не получают сигнала сжаться (`avail` глобальный и неотрицательный до `11.52 GiB`, а индивидуального `avail < 0` для «переевшего» запроса не существует).
2. **Между пулами — неразрешимая дилемма статических лимитов (Catch-22)**: если зажать `prod` статическим лимитом `6 GiB`, чтобы защитить его днём от `adhoc`, то ночью при пустом `adhoc` пул `prod` задыхается в `6 GiB` и вылетает по `20 GiB disk_full` при `8.4 GiB` простаивающей рядом памяти.

### 4.2. `Branch` (`allocator = "scheduler"` — реальный C++ `TComputeScheduler`)
В режиме `scheduler` каждый вызов уходит в C++ ([kqp_schedulable_memory.cpp](file:///home/kz/g/ydb/memory-model/ydb/core/kqp/runtime/scheduler/kqp_schedulable_memory.cpp) и [snapshot.cpp](file:///home/kz/g/ydb/memory-model/ydb/core/kqp/runtime/scheduler/tree/snapshot.cpp)):

1. **Спрос запроса (bottom-up, каждые `500 мс`)** ([snapshot.cpp](file:///home/kz/g/ydb/memory-model/ydb/core/kqp/runtime/scheduler/tree/snapshot.cpp#L401-L414)):
   $$D_q = \max\bigl(D_q^{\text{declared}},\ U_q + P_q^{\text{opt}}\bigr)$$
   где $U_q$ — фактически удерживаемая память (`MemoryUsage`), $P_q^{\text{opt}}$ — размер последнего отклонённого `optional`-запроса (`PendingOptionalDemand`), $D_q^{\text{declared}}$ — заявленный спрос (`M+E` либо рабочий объём `UpdateMemInfo`).
2. **Трёхпроходный иерархический Water-Filling с инфляцией под mandatory-резерв** ([snapshot.cpp](file:///home/kz/g/ydb/memory-model/ydb/core/kqp/runtime/scheduler/tree/snapshot.cpp#L162-L198)):
   - Активный спрос инфлируется на резерв $r = 20\%$: $D_i^{\text{inf}} = \lceil D_i / (1 - r) \rceil = \lceil D_i / 0.8 \rceil$, чтобы запрос с рабочим набором $D_i$ получил `MemoryFairShare` $= D_i / 0.8$, и его эластичный потолок $0.8 \cdot \text{MemoryFairShare}$ в точности вместил $D_i$ без ложного спиллинга!
   - **Проход 1**: max-min взвешенное заполнение заявленного спроса $D_i^{\text{inf}}$. Короткие/средние запросы (`Q3 ~ 2.7G`, `Q16 ~ 3.5G`, `Q18 ~ 5.5G`) получают **100% своей потребности**, а остаток пула делится поровну между тяжёлыми гигантами.
   - **Проход 2**: свободный остаток (`headroom`) отдаётся только **активным** пулам/запросам (`HasActiveMemoryConsumer == true`), поэтому спящий соседний пул (`adhoc` ночью) получает `0` лишнего headroom, а активный `prod` получает все `14.4 GiB`.
   - **Проход 3**: если даже лимиты всех активных детей насыщены, остаток распределяется до статических `MemoryLimit`.
3. **Атомарный допуск и индивидуальный знаковый `GetAvailability()`** ([kqp_schedulable_memory.cpp](file:///home/kz/g/ydb/memory-model/ydb/core/kqp/runtime/scheduler/kqp_schedulable_memory.cpp#L86-L169), [kqp_schedulable_memory.cpp#L263-L287](file:///home/kz/g/ydb/memory-model/ydb/core/kqp/runtime/scheduler/kqp_schedulable_memory.cpp#L263-L287)):
   - При `optional = true` запрос ограничен эластичным потолком $\lfloor 0.8 \cdot F_q \rfloor$ (где $F_q$ — `query->MemoryFairShare`), а вверх по родителям — достижимой долей `childReachable` с учётом уже занятой памяти соседей.
   - При `optional = false` (mandatory) запрос может использовать 20%-ю подушку своего собственного `MemoryFairShare` вплоть до $1.0 \cdot F_q$, **но не может пробить свой `F_q` и украсть память у соседних запросов того же пула**! Именно это убивает runaway non-spillable запрос на его индивидуальной доле (`4.8G` в `S2`, `7.2G` в `S3a`), спасая соседей.
   - `GetAvailability()` возвращает **знаковое** число $\lfloor 0.8 \cdot F_q \rfloor - U_q$ (с минимумом по достижимым долям предков): как только пришёл новый запрос и следующий снапшот уменьшил $F_q$ старого «тяжеловеса» ниже его текущего $U_q / 0.8$, **именно этот тяжеловес** (и только он!) мгновенно видит `GetAvailability() < 0`.

---

## 5. Три уровня операторов и построчная сверка `CPP_PATCH` с реальным C++-патчем

Чтобы честно отделить то, что работает уже сегодня вообще без правок операторов, то, что даёт минимальная ~150-строчная адаптация двух главных операторов, и то, что требует глубокой переделки структур данных в будущем, в [showcase.py](file:///home/kz/g/ydb/memory-model/ydb/core/kqp/runtime/scheduler/ut/simulator/bench/tpch/showcase.py#L40-L168) введены три уровня:

| Механизм оператора | `REACTIVE` (текущий прод) | `CPP_PATCH` (коммит `2547855229b`) | `FULL_MODEL` (исследование будущего) |
|---|---|---|---|
| Запрос памяти на рост хеш-таблицы / бакетов | `optional = False` (mandatory до жёлтой зоны) | **`optional = True`** (`RequestExtraMemory(..., true)`) | `optional = True` |
| Проверка давления на «плато» / между аллокациями | Нет (жёлтая зона проверяется только в `AllocateQuota` / `SpillWhile`) | **Да, в фазах Build и Aggregation**: при `avail < 0` вытесняет бакеты и вызывает `TryShrinkMemory()` | Да, во всех фазах |
| Отдача освобождённых страниц планировщику (`TryShrinkMemory`) | Только при излишке `> 32 MiB` (`MinMemFreeSize`); в `DqHashCombine` арена не сбрасывается до конца стадии | **При `avail < 0` порог снижен до `1 MiB`**; в `DqHashCombine` `Map.Reset() + Store->Clear() + TryShrinkMemory()` (`512 MiB/s`) | Да (`512 MiB/s`) |
| Репорт ожидаемого рабочего набора (`UpdateMemInfo` $\to$ `Demand`) | Нет (только стартовый `M+E`) | **Да** (`BuildLogicalBytes * 2` в Build, масштабирование к `activeBuckets` в `Probing`) | Да |
| Вытеснение уже построенной `TNeumannJoinTable` **посреди фазы `Probing`** | **Нет** | **НЕТ (честно отключено!)** | **Да** (требует перестройки `TNeumannJoinTable` на лету) |
| Обратимое расширение бакетов после ухода соседа (`reversible`) | Нет | **НЕТ (спилл бакета необратим)** | **Да** (при `per_task_avail > 192 MiB`) |
| Гистерезис ожидания (`patience`) и учёт write-amplification (`cost_aware`) | Нет | **НЕТ (`patience = 0`, `cost_aware = False`)** | **Да** (`patience = 0.1 с`, `amp > 2.5`) |

### Построчная проверка: в `CPP_PATCH` нет ни одной возможности, которой нет в C++-коммите `2547855229b`

1. **Запрет вытеснения join-индекса в фазе `Probing`** — явно прописан в [showcase.py](file:///home/kz/g/ydb/memory-model/ydb/core/kqp/runtime/scheduler/ut/simulator/bench/tpch/showcase.py#L134-L137):
   ```python
   # In C++, once TNeumannJoinTable is built (join phase == 2), CPP_PATCH cannot evict it mid-probe.
   if tier == "cpp_patch" and self.stage.family == "join" and phase >= 2:
       return
   ```
   В реальном C++ [dq_join_common.h](file:///home/kz/g/ydb/memory-model/ydb/library/yql/dq/comp_nodes/dq_join_common.h#L1060-L1135) вытеснение бакетов работает в состояниях `FetchingBuild` (`phase == 0`), `BuildingInMemoryTable` (`phase == 1`) и для буферов отложенных спилл-партиций в `Probing`, но уже построенные `TTable` (`TNeumannJoinTable`) в памяти заморожены. Симулятор воспроизводит это ограничение **буквально** — именно поэтому в сценарии `S5b` (`Q9` в фазе `Probing` на 95-й секунде + всплеск `2 x Mandatory Q18`) `CPP_PATCH` в симуляторе **честно падает** (`[FAIL]`), как и на реальном движке, и проходит только `FULL_MODEL`.
2. **Необратимость спиллинга (`reversible = False`)**: если бакет в `CPP_PATCH` однажды выбран к вытеснению (`self.external` вырос), он остаётся на диске до конца стадии и обязан заплатить и записью `probe`-потока (`self.external * self.probe`), и дисковым чтением в `phase == 3`, и CPU-реплеем.
3. **Немедленный возврат страниц при отрицательном `avail`**: в C++ без нашего патча `TDqMemoryQuota::DoTryShrinkMemory()` держал до `32 MiB` свободных страниц в кэше каждого таска (на 48 тасках `Q4` это до **`1.5 GiB` запертой в кэшах памяти!**), а `DqHashCombine::InitiateSpillingAsync()` делал `Map->Clear()` (оставляя выделенный массив слотов Robin-Hood хеш-таблицы пикового размера!) и не вызывал `Store->Clear()` / `TryShrinkMemory()`. В `2547855229b` оба этих удерживания устранены ([dq_compute_memory_quota.h](file:///home/kz/g/ydb/memory-model/ydb/library/yql/dq/actors/compute/dq_compute_memory_quota.h#L197-L214), [dq_hash_combine.cpp](file:///home/kz/g/ydb/memory-model/ydb/library/yql/dq/comp_nodes/dq_hash_combine.cpp#L938-L953)) и покрыты модульными C++-тестами `ShrinkUnderNegativeAvailabilityPressure` и `OperatorMemoryQuotaProactiveSpillAndShrink`.

---

## 6. Реестр упрощений модели и потенциальных расхождений с живым прогоном («Защита результата»)

Ниже перечислены **все** места, где реальный кластер YDB устроен сложнее потоковой модели. Для каждого указано, в какую сторону оно может сдвинуть живой прогон и почему возможное расхождение относится к механике конкретных операторов/аллокатора, а **не** опровергает алгоритм `TComputeScheduler`.

### 6.1. Коллективная реакция $N$ тасков одной стадии на общий отрицательный `GetMemoryAvailability()` (риск избыточного спиллинга)
- **Как в C++**: при `enable_task_aware_memory_availability: false` метод `TQueryQuotaManager::GetMemoryAvailability()` возвращает всем $N$ параллельным таскам запроса **один и тот же общий дефицит запроса** (например, `-300 MiB`). Включить старый флаг `enable_task_aware_memory_availability: true` нельзя, так как он умножает резерв вызывающего таска на общее число всех тасков запроса (включая 40 лёгких сканов по 1 MiB) и вызывает ложный спиллинг даже на пустом кластере.
- **Как в симуляторе**: в [showcase.py](file:///home/kz/g/ydb/memory-model/ydb/core/kqp/runtime/scheduler/ut/simulator/bench/tpch/showcase.py#L48-L55) `TieredBehavior.fraction` делит `available / stage.tasks`, то есть каждый из $N=10$ тасков берёт на себя $1/N$ дефицита запроса, а в C++ все 10 тасков одновременно видят `-300 MiB` и до того, как первые таски успеют завершить асинхронную запись блобов на диск и вызвать `FreeQuota()`, все 10 могут начать сбрасывать бакеты параллельно.
- **Как проявится на живом кластере и как диагностировать**: `CPP_PATCH | Branch` в `S2` или `S4` может сбросить на диск **больше** бакетов, чем в симуляции (увеличив `SpillingComputeBytes` и `disk_peak`). В `metrics.csv` это видно как резкий провал `pool_prod_MemoryUsage` существенно *ниже* `pool_prod_MemoryFairShare * 0.8`. Лечится делением только *отрицательного* дефицита между тасками с ненулевым `TotalExtraMemory` в `TQueryMemoryAccounting`, без изменения `TComputeScheduler`.

### 6.2. Дискретность спиллинга агрегации в `DqHashCombine` («всё или ничего» против 1/64 бакетов)
- **Как в C++**: `THybridHashJoin` действительно вытесняет бакеты по одному из 64 (`TBucketsSpiller::SpillWhile`), но `DqHashCombine::InitiateSpillingAsync()` при первом же входе в спиллинг выгружает на диск **сразу все 128 бакетов** хеш-таблицы агрегации и переходит во внешний режим (`FlushSpillingInputAsync`).
- **Как в симуляторе**: `Operator` использует единое разбиение `partitions = 64` и для `join`, и для `aggregate`.
- **Почему это НЕ затрагивает базовые выводы `S1`–`S4`**: во всех ключевых сценариях `S1`, `S2`, `S3a`, `S3b`, `S4` гиганты, которые должны потесниться и уйти в частичный спиллинг (`Q4 S9 19.8G`, `Q9`, `Q10 S11 14.7G`, `Q13 S7 30.4G`) — это **`THybridHashJoin`**, где 64-бакетное частичное вытеснение реально существует в C++! А главная тяжёлая агрегация `Q18 S9 (5.4G)` в `S1` и `S3a` намеренно запущена с `EnableSpillingNodes = "None"` (mandatory) и вообще не спиллит. Разница может проявиться только на `Q4 S7 (4.2G)` или в случайных сидах `MC1`/`MC2` (чуть больший объём записи `SpillingComputeBytes` у агрегаций в реальности).

### 6.3. Страничная фрагментация `TScopedAlloc` / MKQL-аллокатора
- **Как в C++**: `TDqMemoryQuota::TryShrinkMemory()` вызывает `Alloc->ReleaseFreePages()`, который возвращает только **целиком пустые** страницы MKQL-аллокатора. Если в fused-стадии (например, `Q13 S7`: `LeftJoin (BlockHash) + Aggregate:Intermediate` или `Q4 S9`: `InnerJoin (BlockHash) + Map + Aggregate:Intermediate`) объекты промежуточного комбайнера или соседних невытесненных бакетов чередуются на тех же страницах аллокатора, `Alloc->GetAllocated()` уменьшится слабее, чем `Alloc->GetUsed()`.
- **Как в симуляторе**: память оператора квантована блоками по `1 MiB` без внутренней фрагментации страниц между живыми и мёртвыми бакетами.
- **Как диагностировать**: в `diag.json` видны большие `SpillingComputeBytes`, но `pool_prod_MemoryUsage` в `metrics.csv` снижается непропорционально слабо. Это классическая проблема размещения буферов бакетов в отдельных страницах/субпулах MKQL, а не логики квот планировщика.

### 6.4. Ретроактивный mandatory-OOM многостадийных запросов (`Q9` в ~1% сидов `MC1`/`MC2`)
- **Как в C++ (и в симуляторе!)**: это **не расхождение**, а реальный эффект, который симулятор *сам нашёл* благодаря вызову настоящего `TSchedulableMemory::TryIncreaseUsage` ([kqp_schedulable_memory.cpp](file:///home/kz/g/ydb/memory-model/ydb/core/kqp/runtime/scheduler/kqp_schedulable_memory.cpp#L117-L120)):
  ```cpp
  const ui64 leafShare = leaf->MemoryFairShare;
  if (!TryIncrease(leaf->MemoryUsage, bytes, optional ? GetElasticLimit(leafShare) : leafShare)) {
      return false;
  }
  ```
  Если ранние стадии `Q9` на полупустом кластере легально построили `3.5–4 GiB` `TNeumannJoinTable` через `optional = true` и перешли в `Probing` (где сжаться уже нельзя), а затем пришло несколько новых запросов и `Q9->MemoryFairShare` упал до `2.5 GiB < Q9->MemoryUsage`, то следующая стадия `Q9` при запросе даже `1–8 MiB` **mandatory** (`optional = false`) памяти для старта таска или канального буфера получает жёсткий отказ (`leaf->MemoryUsage + bytes > leafShare`).
- **Значение для защиты**: в симуляции это случается в `5/500` запросов `MC1` (`1%`) при двукратном падении `disk_full` (`51 -> 27`). Если на живом прогоне `MC1`/`MC2` встретится одиночный OOM `Q9` при старте поздней стадии — это ожидаемое, уже предсказанное моделью поведение текущей формулы `leafShare`, которое легко лечится либо резервированием `M` всех стадий графа заранее, либо разрешением небольших mandatory-аллокаций из пулового резерва при `MemoryUsage > leafShare`.

### 6.5. Прочие контролируемые упрощения конвейера
1. **Один доминирующий оператор на fused-стадию**: промежуточный `DqHashCombine` (с собственным лимитом `128 MiB` на таск до bypass) внутри join-стадии не моделируется отдельным вторым автоматом памяти — его вклад уже включён в измеренный `raw["peak"]` стадии из `sf50.json`.
2. **Плавный (fluid) CPU и диск без OS/акторного джиттера**: шаг `100 мс` не моделирует задержки очередей акторов, мьютексы компиляции, паузы фоновых компакций ColumnShard и деградацию IOPS файловой системы на десятках мелких файлов спиллинга. На живом железе это может сдвинуть абсолютные времена стадий на `5–15%` (для чего в [live_runner.py](file:///home/kz/g/ydb/memory-model/ydb/core/kqp/runtime/scheduler/ut/simulator/bench/tpch/live_runner.py) есть `--time-scale` для детерминированных пересечений и многосидовые `MC1`–`MC4`, не зависящие от точной секунды прихода).
3. **Заряженная квота (`MemoryUsage`), а не физический RSS процесса `ydbd`**: и симулятор, и планировщик работают в терминах квот MKQL/каналов (`RM/Memory` и `pool_*_MemoryUsage`). Физический RSS процесса `ydbd` включает кэши ColumnShard, Arrow-батчи сканов вне MKQL и кэш аллокатора системы (поэтому на тестовом стенде под `14.4 GiB` KQP-памяти выделен `72 GiB` cgroup, [measurements.md](file:///home/kz/g/ydb/memory-model/ydb/core/kqp/runtime/scheduler/ut/simulator/bench/tpch/measurements.md#L3-L7)).

---

## 7. Матрица быстрой диагностики результатов живого прогона

Если на реальном кластере какой-то сценарий отклонится от эталонной таблицы из [LIVE_CLUSTER_AGENT_GUIDE.md](file:///home/kz/g/ydb/memory-model/ydb/core/kqp/runtime/scheduler/ut/simulator/bench/tpch/LIVE_CLUSTER_AGENT_GUIDE.md), причина однозначно определяется по трём артефактам `live_runner.py` (`summary.json`, `metrics.csv`, `*.diag.json`):

| Наблюдение на живом кластере | Что проверить в `metrics.csv` и `*.diag.json` | Вывод (где причина) |
|---|---|---|
| В `S1` на `REACTIVE \| Branch` падает `Q18` | Посмотреть `pool_prod_MemoryUsage` и `pool_prod_MemoryFairShare` в `metrics.csv` в момент старта `Q18` (`t=24s`) | Если к `t=24s` `Q4` уже почти завершился или ещё не набрал память — сдвинулся тайминг I/O (подстроить `--time-scale`). Если `Q4/Q9` пробили `3.6 GiB` без спиллинга — проверить, что в YAML реально включён `enable_compute_scheduler_memory: true` и запрос шёл в именованный `pool_prod`, а не в `default`. |
| В `S2` / `S4-day` на `CPP_PATCH \| Branch` выживает runaway-запрос или соседи бьются в `20 GiB disk_full` | Посмотреть `peak` у runaway-запроса и `SpillingComputeBytes` у `Q13`/`Q10` | Если runaway `Q4`/`Q22` не упал на `~4.8–7.2 GiB` — не сработала `PRAGMA ydb.EnableSpillingNodes = "None";` (проверить его `SpillingComputeBytes == 0`). Если runaway упал вовремя, но `Q13+Q10` всё равно выбили `20 GiB` диска — сработала коллективная перереакция 10 тасков на общий `avail < 0` (п. 6.1) либо страничная фрагментация MKQL (п. 6.3). |
| В `S3a` / `S3b` средние запросы (`Q3`, `Q14`, `Q16`) всё равно заметно спиллят на `CPP_PATCH \| Branch` | Сравнить `pool_prod_MemoryDemand` в `metrics.csv` и `SpillingComputeBytes` по стадиям `Q3`/`Q16` | Если `enable_task_aware_memory_availability` случайно оставлен `true` — выключить в `false` (умножение на 40–60 тасков вызывает ложный спилл). Если он `false`, проверить репорт `UpdateMemInfo` в `ScalarHash` (`Q3`/`Q16` используют `DqScalarHashJoin` поверх `THybridHashJoin`). |
| В `MC1` / `MC2` на `CPP_PATCH \| Branch` редкий OOM у `Q9` на поздней стадии при свободном месте в узле | В `stderr` запроса: `Not enough memory for query` или `cannot_allocate_memory` при `allocatedMemory > MemoryFairShare` | Подтверждение предсказанного симуляцией эффекта ретроактивного сжатия `leaf->MemoryFairShare` после постройки `TNeumannJoinTable` (п. 6.4). |

---

## 8. Итоговое резюме для защиты архитектурного решения

1. **Ядро планировщика в симуляции подлинное**: все решения о долях пулов и запросов, резерве mandatory-памяти, cold-start и эластичных отказах принимает **реальный C++-код ветки `memory-scheduling/4`**, а не упрощённая Python-формула.
2. **Нагрузка подлинная**: графы стадий, кардинальности, времена CPU/сервиса и коэффициенты упаковки сняты с реального узла YDB на TPC-H SF50 и верифицированы на бюджете `14.4 GiB` с медианной точностью **1.8% по памяти и 4.7% по времени**.
3. **Модель операторов консервативна**: в `REACTIVE` нет ни одной доработки, а в `CPP_PATCH` честно сохранены все фундаментальные ограничения текущей C++-архитектуры (невозможность вытеснить построенную `TNeumannJoinTable` в фазе `Probing`, необратимость спиллинга бакетов, обязательность записи соответствующей доли `probe`-потока на диск и чтения обратно через общую полосу `2 GiB/s` и жёсткий лимит `20 GiB`).
4. Следовательно, любое возможное расхождение на живом кластере локализуется в конкретном инженерном слое **интеграции операторов/аллокатора с квотой** (раздел 6 и матрица раздела 7), тогда как сама модель иерархического per-query / cross-pool распределения памяти в `TComputeScheduler` доказанно устраняет обе фундаментальные проблемы `stable-26-4-1` (FCFS-захват памяти внутри пула и Catch-22 статических лимитов между пулами).
