# 多样/多件存入与多标签打印实施计划

> 状态：待确认后实施（尚未改动任何代码）
> 日期：2026-12-15

## 一、已确认的产品决策

1. **同类多件共用一个标签码**：一类物品（如牛奶 5 瓶）只生成 1 个 8 位编码 / 1 个二维码，打印 5 张标签，每张标签右上角用 `1/5`、`2/5`…`5/5` 区分；台账只记 1 行 `quantity=5`。件数为 1 时也显示 `1/1`（所有标签都带序号）。
2. **多类一次确认、一次开锁**：一次登录登记的所有种类属于同一批次（`group_id`）。学生把整组套袋、贴好标后，扫本批**任意一张**标签 → 整批待入库记录一起转为正式入库，只下发 1 条开锁指令；再扫同批其他标签不重复开锁。
3. **额度管理改为双额度**：
   - 最多存放 **x 类**（默认 5，沿用 `users.quota` 列，语义由"件"改为"类"）；
   - 每类最多存放 **x 件**（新增 `users.quota_per_class`，默认 8）。
   - 宿管/超管在账号管理中按人调整这两个数值；触控屏登记时据此限制种类数与每类件数。

## 二、触控屏存入页（`pi/static/kiosk.html`）

### 1. 新增说明文案
在 `#scr-store` 顶部增加醒目提示条（黄底），完整文案：
- 「有几样物品就需要打印几个标签，所有物品上都需要贴标签，「无标签物品」会被清除。」
- 「请同学们自己的一组物品都套好袋子，再贴标签存入。」

### 2. 种类数选择
- 顶部步进器「存入种类数」：`1` ~ 上限（取「账号剩余类数额度」与「单次上限 5」的较小值；离线/宿管默认 5），默认 1。
- 每类一张登记卡片，卡片内含：
  - 物品名称输入框（沿用 `QUICK` 快捷词，快捷词目标指向当前聚焦/最后操作的卡片输入框）；
  - 7 类分类按钮（沿用 `CATS` / `QUICK`，无「其他」快捷词）；
  - 「件数」步进器：`1` ~ 该账号每类件数上限（默认 8），默认 1。

### 3. 保存与打印
- 保存按钮动态显示：「确认存入并打印 N 张标签」（N = 各类件数之和，最多 5×8=40）。
- 提交期间禁用按钮，显示打印进度「正在打印第 x/N 张标签…」。
- 校验：每类名称必填；至少 1 类；超过剩余类数额度或每类件数上限时前端提示、后端也硬校验。

### 4. 扫码确认页（`#scr-confirm_store`）
- 展示本批各类摘要与总标签张数；编码取本批代表码（见下）。
- 提示文案显示「本批 X 类共 Y 件，限时 Z；扫描本批任意一张标签即可整批入库并开锁」。限时=首件 60s + 每多一件 15s + 每多一类 60s；离线登记超时只返回首页、保留本机不取消。
- 扫码后清理本批全部 `AWAITING` 记录。

## 三、标签版式（`pi/printer.py`）

- `print_label(...)` 增加参数 `seq: int = 0, total: int = 0`（取 `0/0` 时按 `1/1` 处理，保证老调用也有序号）。
- 所有标签都在右栏右上角绘制 `seq/total` 徽标：**白底、细黑边框、黑字**（圆角矩形，约 `H*0.105` 字号），不遮日号大字与名称。
- 二维码内容与 8 位编码不变，同组多张标签完全相同，仅序号不同。
- 实际出纸：TSPL 逐张打印，每张 PNG 仍落 `pi/data/labels/`（文件名含 `code_时间戳` 可能同秒覆盖，改为带 `_seq` 后缀）。

## 四、数据结构

### 1. `items` 表（`server/db.py`）
- 新增列 `group_id VARCHAR(32) DEFAULT ''`（SQLite / MySQL 均按现有 `ALTER TABLE` 迁移惯例补齐）。
- 同一次登记的多类行共享 `group_id`；旧接口/旧数据 `group_id=''` 按单件兼容处理。

### 2. `users` 表（`server/db.py`）
- `quota`：语义改为「最多存放类数」，默认 5，范围 1~50（旧数据值保留）。
- 新增 `quota_per_class`：每类最多件数，默认 8，范围 1~50（SQLite `INTEGER NOT NULL DEFAULT 8` / MySQL `INT NOT NULL DEFAULT 8`）。
- `SCHEMA`、`SCHEMA_MYSQL`、`init()` 迁移都要同步。

## 五、后端接口（`server/main.py`）

### 1. 批量登记
新增 `POST /api/v1/kiosk/items/batch`（Pi 鉴权）：
- 请求：`{items: [{name, category, quantity}], fridge_id, login_ticket, group_id, expire_at?}`
- 校验：
  - 登录 ticket 有效；学生按冰箱所属楼自动修正 `building`；楼宇暂停存入时拦截 403；
  - `1 <= len(items) <= 5`；每类名称非空；`1 <= quantity <= 该账号 quota_per_class`；
  - 额度：在库类数（`active` 状态行）+ 本批类数 - 已有同批待确认不重复计 ≤ `quota`，超出 400 明确提示剩余类数；
- 事务内插入全部 `awaiting_scan` 行，共享 `group_id`，返回 `{items: [{code,name,category,quantity,sequence,total,keep_until,batch_no,owner_name,room}], group_id, will_be}`。
- 宿管/超管登记仍挂「未认领」，入库后进待认领区；学生登记为本人。

### 2. 确认入库（改造 `confirm-store`）
- 根据 code 找到行；若 `group_id` 非空，把同 `group_id` 下所有 `awaiting_scan` 行一起置为 `active`（或宿管代登记为 `pending_claim`）；
- 只为本次扫到的 code 生成 1 条 `unlock_commands` 并完成排队闭环；
- 若本批已入库，返回 `already: true` 且不再开锁；
- `group_id=''` 的旧行仍按原单件逻辑处理。

### 3. 作废与超时
- `POST /api/v1/kiosk/items/{code}/cancel-store`：同 `group_id` 的所有 `awaiting_scan` 行一并置 `cancelled`。
- 后端兜底改为与屏幕同公式计算并加 2 分钟余量（`await_scan_seconds`）；确认入库与 `awaiting_scan_loop` 共用，1 件 1 类=3 分钟，5 类 40 件=16 分 45 秒。
- 旧接口 `POST /api/v1/kiosk/items` 保留，写入 `group_id=''` 以兼容旧 Pi。

### 4. 额度接口
- `POST /api/v1/users/{user_id}/quota`：请求体扩展为 `{quota?: int, quota_per_class?: int}`（只传其一则只改其一），范围均 1~50，返回两值。
- `CreateUserReq`（`POST /api/v1/admin/users`）增加 `quota_per_class: int = 8`，校验并入库。
- `AdminEditUserReq`（`POST /api/v1/admin/users/{id}/edit`）增加 `quota_per_class`，加入 `allowed` 并校验。
- `enforce_quota(user_id, role, add_classes=1)` 改为按在库类数校验；新增辅助 `check_quantity(user_id, quantity)` 校验每类件数上限；`/api/v1/items`（学生网页/小程序自助补录）同样调用；认领物品也按类数校验。

## 六、Pi 侧接口与离线链路（`pi/app.py`）

- `RegisterItemReq` / `OfflineItemReq` 扩展为批量：`items: [{name, category, quantity}]`（保留旧单物品字段兼容）。
- `POST /api/register_item`：
  - 生成 `group_id`（uuid hex 截断），转发到 `/api/v1/kiosk/items/batch`；
  - 按返回逐类、逐件调用 `printer.print_label(..., seq=k, total=N)`，日志记录打印张数；
  - 记录本批 `AWAITING`（含 `group_id`），返回前端展示所需摘要（各类 code/name/quantity/total、代表 code、keep_until、batch_no、print 状态）。
- `POST /api/offline_item`：
  - 离线批量生成：每类 1 个本机 code、共享 `group_id`，写入 `offline_items.jsonl`（含 quantity）；逐张打印标签带 `k/N`；登记 `AWAITING`。
- `POST /api/confirm_store`：
  - 离线：扫到任一 code → 本机按 `group_id` 将该批全部记录标 `confirmed`，开锁一次，清整批 `AWAITING`；
  - 在线：调用后端 `confirm-store`（后端整批确认 + 单条开锁），清整批 `AWAITING`。
- `POST /api/cancel_store`：在线按 code 调后端作废，后端整批作废；离线不取消（维持现状）。
- `GET /api/login_status` / `GET /api/fridge_state`：返回当前用户的 `quota`、`quota_per_class`（学生）；离线返回默认 5 / 8，供触控屏限制步进器上限。
- `sync_offline_items`：已携带 `quantity`，无需大改；同组记录逐行补录进待认领区。

## 七、额度管理前端

- `web/js/views/manager.js`：
  - 账号管理表格「额度」列显示 `x 类 · 每类 y 件`；
  - 「额度」按钮弹窗改为两个数字输入（最多类数、每类最多件数）；新增账号、编辑资料表单同样增加两项（默认 5 / 8）。
- `web/js/views/student.js`：学生页额度展示改为「最多 5 类 · 每类最多 8 件」。
- `miniprogram/pages/manager/`：wxml 展示与 js 额度修改弹窗同步为双额度（学生页如有额度显示一并更新）。

## 八、测试与回归（`server/scripts/test_planb.py`）

新增断言：
- 批量登记 2 类（5 件、1 件）→ 生成 2 行共享 `group_id`，quantity 正确；
- 6 类 / 件数超 `quota_per_class` / 名称为空 / 超额 → 400 且无残留行；
- 扫同批任一 code → 整批转 `active`，仅 1 条 `unlock_commands`；再扫同批其他 code 返回 `already` 不新增开锁；
- `cancel-store` 整批作废；旧接口无 `group_id` 仍单件工作；
- 双额度接口：设置 `quota` 与 `quota_per_class`、范围校验、超出类数拦截；
- 离线批量：登记、扫码整组确认、联网补录 quantity 正确；
- `printer.py`：`seq=1,total=5` 与 `total=1` 渲染不报错、产物不同；
- `kiosk.html` 源码断言：含两条说明文案、种类数上限 5、件数上限 8、批量字段与 `group_id`；
- 更新受影响的旧断言（额度文案「5 件」→ 双额度语义等）。

## 九、部署步骤

1. Pi：备份后覆盖 `pi/app.py`、`pi/printer.py`、`pi/static/kiosk.html`，重启 `fridge-pi` 服务并重载 kiosk 页面。
2. NAS：备份后覆盖 `server/main.py`、`server/db.py`、`web/js/views/manager.js`、`web/js/views/student.js`，重启 `fridge-server`；确认 `items.group_id`、`users.quota_per_class` 迁移成功及 healthz 正常（不覆盖 `config.yaml`）。
3. 小程序（如启用）：同步更新 `miniprogram/pages/manager/` 后由用户重新上传体验版。
4. 桌面生成同步包并给出更新命令；仅在用户明确要求时 commit / push。

## 十、已知边界与假设

- 同类多件整组台账为一行，取出/依规清理/认领针对整组；不支持单瓶拆分取出（符合「一组共用一个码」决策）。
- 额度按「类（行）」计，不按物理件数累加；一类 8 件仍占 1 个类额度。
- 一次登记最多 40 张标签，逐张 TSPL 打印耗时较长，页面需显示进度并禁用重复提交。
- 旧数据 `quota` 原值保留并解释为「类数」；`quota_per_class` 老用户迁移后默认 8。
- 宿管/超管不占学生额度，但触控屏单次仍受 5 类 × 每类 8 件（或按其默认额度）限制。
