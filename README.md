# 展台调平配垫服务

木工在拼展台时，几块台面要拼到同一高度。这个服务登记板脚的未垫高度、现场垫片的
厚度与总片数，按"先少返工、再少用片"的规则开出一张配垫单；已拧紧的脚和实际叠法
会保留在记录里，高度记错时更正后再开单，就会把需要改叠法的紧固脚列为返工。

装配不停也能盘点：为某个垫片型号开一张两轮盘点单，开单时记下账面总片数；数完
第一轮散片交数即开始第二轮。每轮把数到的散片加上轮初及本轮每笔实装变动后的在用
片数，得到该轮可能的实存数；两轮共有的实存数逐个列出并附实存减账面的差额，没有
共同值就提示重盘。

* 尺寸单位统一为**十分之一毫米**（0.1 mm），全部接口输入输出都是整数。
* 每脚最多叠两片，垫后所有脚必须同高；各厚度用量不得超过登记的总片数。
* 开单只给建议，绝不改动实装记录；找不到可行配法时也照常留一张单并写明原因。
* 盘点期间照常登记实装，盒中散片只随实装领退变动；每次只开一张盘点单，
  所盘型号结盘后才能删除。

## 启动

```bash
docker compose up --build
```

然后打开：

* 交互式接口文档：<http://localhost:8000/docs>
* 健康检查：<http://localhost:8000/health>

SQLite 文件位于命名卷 `stand-data` 的 `/data/stand.db`，重建容器不丢数据。
删库重来：`docker compose down -v`。

不用 Docker 时：

```bash
python3 -m pip install -r requirements.txt
DATABASE_URL=sqlite:///./data/stand.db uvicorn app.main:app --reload
```

跑测试：`python3 -m pytest -q`（不依赖 Docker，使用临时 SQLite 文件）。

## 数据模型

| 资源 | 说明 |
| --- | --- |
| `shim_types` | 垫片型号：名称、厚度、总片数。至多 4 种，名称与厚度不可重复。 |
| `feet` | 板脚：名称、未垫高度（最新值）、是否拧紧、实际叠法（型号 id 列表）。总脚数 2～6。 |
| `height_records` | 每次登记或更正高度都追加一条，最新的即当前值。 |
| `tightening_records` | 每次登记/撤销紧固都追加一条，保留实际叠法。 |
| `shim_sheets` / `sheet_lines` | 配垫单快照：目标高度、各脚建议叠法、用量、返工脚、单据生成时的脚状态与垫片目录。 |
| `stock_counts` | 盘点单：所盘型号快照、开单账面总片数、两轮状态与各轮散片数、候选实存数、共同值。 |
| `stock_count_events` | 盘点期间的实装变动台账：每笔实装提交、撤销紧固、删脚归还后的在用片数。 |

实际叠法用垫片型号 id 表示，例如 `[1, 2]` 表示一片 1 号垫片加一片 2 号垫片。
单据行同时返回 `stack_detail`（型号名与厚度），便于现场核对。

## 求解规则（`app/solver.py`）

1. 枚举所有能让全部板脚同高的目标高度——每脚的可达高度至多 `1 + T + T(T+1)/2`
   个（T ≤ 4），取交集后逐目标做小规模动态规划。
2. 每脚叠法只能是空、单片的某型号、或两片（可同型号）的组合。
3. 紧固脚：
   * 建议叠法与其实际叠法相同 → **保留**，其实装垫片继续计入该型号用量；
   * 不同 → 记为**返工**，原实装垫片释放回库存，新叠法重新占用片数。
   * 连"不垫片"也是一种叠法，所以实际为空、建议为空时不算返工。
4. 目标按字典序比较：`(返工脚数, 总片数)` 最小；再按目标高度、用量向量排序，保证同样
   输入永远得到同一张单。
5. 不可行的情况：没有任何共同高度（`无法用每脚至多两片垫片让所有板脚达到同一高度`），
   或共同高度存在但片数不够（`…总片数不足…`）。

## 盘点规则（两轮）

1. `POST /stock-counts` 选一个型号开单，同时只能有一张进行中的盘点单；开单时记下
   **账面总片数**与当前在用片数（拧紧脚的实际叠法里该型号的片数），随后开始第一轮。
2. 数第一轮盒中散片，`POST /stock-counts/{id}/rounds/1` 交数，**立即开始第二轮**；
   数完再 `POST /stock-counts/{id}/rounds/2` 交数，盘点单结盘。
3. 每轮可能的实存数 = 本轮散片数 +（轮初在用片数、本轮每笔实装变动后的在用片数）
   中的每一个——因为数散片的确切时刻未知，实装又一直在继续。换叠法只按整笔提交后
   的量记账；撤销紧固或删脚视为归还；校验失败的登记不留下任何变动。
4. 结盘时取两轮候选实存数的交集，逐个列出并附 **实存 − 账面** 的差额（负数为少片）；
   交集为空说明两轮数数对不上，单据提示重盘。
5. 同一轮用原片数重报返回该轮原结果（网络重试安全）；报不同片数返回 409。
6. 盘点中的型号不能删除（409），结盘后才行；重启服务后盘点进度与单据照常可查。

## 在 /docs 试一张"更正高度后的返工单"

以下步骤对应 `tests/test_api.py::test_full_rework_flow_after_height_correction`。

1. `POST /shim-types` 两次：

   ```json
   {"label": "10mm", "thickness_dmm": 10, "total_pieces": 8}
   {"label": "20mm", "thickness_dmm": 20, "total_pieces": 8}
   ```

2. `POST /feet` 三次：A=1000、B=990、C=1000。

3. `POST /feet/1/tightening`（A 已拧紧，实际叠了一片 10 和一片 20）：

   ```json
   {"tightened": true, "actual_stack": [1, 2]}
   ```

4. `POST /sheets`。第一张单：目标 1030，A 保留原叠法，B 叠两片 20，C 叠 10+20，
   `rework_count = 0`，`kept_usage = {"10mm": 1, "20mm": 1}`。

5. 发现 A 的未垫高度记错了 10（十分之一毫米），`POST /feet/1/height-correction`：

   ```json
   {"unshimmed_height_dmm": 1010}
   ```

   高度历史新增一条；A 的 `tightened` 与 `actual_stack` 不变。

6. 再 `POST /sheets`。第二张单：目标 1010，`rework_feet = ["A"]`，
   A 的 `stack = []`（原 30 的叠法必须拆掉），B 补一片 20、C 补一片 10，
   `total_pieces = 2`，`kept_usage` 归零、`new_usage = {"10mm": 1, "20mm": 1}`。
   A 的 `actual_stack` 仍显示 `[1, 2]`，实装记录没有被开单动作改写。

7. `GET /feet/1/records` 可以看到两条高度记录（1010、1000）和一条紧固记录。

若要试无解单据：把两种垫片的总片数改成 1，再开单，会得到 `feasible=false` 与原因，
单据与各脚的实装记录仍然保存。

## 在 /docs 试一次"两轮后才查出少片"的盘点

以下步骤对应 `tests/test_stock_counts.py::test_shortage_found_only_after_both_rounds`。
账面 10 片，实际丢了一片，单靠第一轮看不出来，两轮交数后交集才锁定实存。

1. `POST /shim-types`：`{"label": "10mm", "thickness_dmm": 10, "total_pieces": 10}`。
2. `POST /feet` 三个脚 A、B、C（高度都填 1000）。
3. `POST /feet/1/tightening`：`{"tightened": true, "actual_stack": [1, 1]}`；
   `POST /feet/2/tightening`：`{"tightened": true, "actual_stack": [1]}`。
   此时在用 3 片，账面散片应为 7 片——但现场丢了一片，盒里只有 6 片。
4. `POST /stock-counts`：`{"shim_type_id": 1}`。单据 `status=round1`，
   `book_total=10`，第一轮 `start_in_use=3`。
5. 盘点期间装配继续：`POST /feet/3/tightening`：`{"actual_stack": [1]}`，
   在用变 4 片（单据第一轮 `events` 里能看到这笔）。
6. 数第一轮散片（在 C 实装前数的是 6 片），`POST /stock-counts/1/rounds/1`：
   `{"loose_count": 6}`。第一轮候选实存 `{6+3, 6+4} = [9, 10]`——还可能账实相符；
   同时第二轮已开始，`start_in_use=4`。
7. 数第二轮散片（C 已领走一片，盒里 5 片），`POST /stock-counts/1/rounds/2`：
   `{"loose_count": 5}`。第二轮候选 `{5+4} = [9]`。
8. 结盘：`common = [{"actual_pieces": 9, "diff": -1}]`——两轮共同实存只有 9，
   比账面少 1 片。若两轮候选没有共同值，`result=recount` 并提示重新盘点。

可再试：同一轮用原片数重报会返回原结果，改报别的片数得到 409；
盘点未结盘时 `DELETE /shim-types/1` 也会得到 409。

## 接口一览

| 方法 | 路径 | 作用 |
| --- | --- | --- |
| POST | `/shim-types` | 登记垫片型号（≤ 4 种） |
| GET | `/shim-types` | 列出垫片型号 |
| PATCH | `/shim-types/{id}` | 更正厚度/总片数/名称 |
| DELETE | `/shim-types/{id}` | 删除型号（历史单据保留快照） |
| POST | `/feet` | 登记板脚（总数 2～6） |
| GET | `/feet` | 列出板脚最新状态 |
| GET | `/feet/{id}` | 板脚详情含历史 |
| DELETE | `/feet/{id}` | 删除板脚（历史单据保留快照） |
| POST | `/feet/{id}/height-correction` | 更正未垫高度并留痕 |
| POST | `/feet/{id}/tightening` | 登记/撤销紧固及实际叠法 |
| GET | `/feet/{id}/records` | 高度与紧固记录（最新在前） |
| POST | `/sheets` | 按最新记录开配垫单 |
| GET | `/sheets` | 配垫单列表 |
| GET | `/sheets/{id}` | 配垫单详情 |
| POST | `/stock-counts` | 开一张两轮盘点单（同时只开一张） |
| GET | `/stock-counts` | 盘点单列表 |
| GET | `/stock-counts/{id}` | 盘点单详情（轮次、候选实存、共同值与差额） |
| POST | `/stock-counts/{id}/rounds/{1\|2}` | 交一轮散片数；交第一轮即开始第二轮 |

## 文件

```
app/solver.py    纯求解器：候选高度枚举 + 每型号用量 DP
app/models.py    SQLAlchemy 模型（脚、历史、垫片、单据快照）
app/schemas.py   Pydantic 请求/响应
app/main.py      FastAPI 路由与单据组装
app/db.py        SQLite 引擎、建表、外键开启
tests/           单元、接口、暴力对拍测试
```
