# wecom-cli 全量能力命令速查

| 能力 | 服务名 | 核心子命令 | 权限说明 |
| --- | --- | --- | --- |
| 用户信息 | `identity` | `whoami` | 默认授权 |
| 消息 | `message` | `aibot sessions list`、`aibot send`、`send`、`files get` | 需授权「消息」 |
| 邮件 | `mail` | `search`、`get`、`send` | 需授权「邮件」 |
| 在线文档与管理 | `doc` | `create`、`import`、`search`、`contents get/append/overwrite`、`minds get`、`flowcharts pages list`、`names/members/rules update` | 需授权「文档」 |
| 在线表格 | `sheet` | `create`、`get`、`workbook get`、`import`、`cells get/set/batchset/append/find/replace`、`ranges *`、`subsheets *`、`style/merge/border/filter/cf/dims/validation/formulas/version *` | 需授权「文档」 |
| 智能表格 | `smartsheet` | `create`、`get`、`import`、`sheets *`、`fields *`、`records list/add/update/delete/query`、`views *`、`charts *`、`files/images *` | 需授权「文档」 |
| 智能文档 | `smartpage` | `create`、`import`、`pages get/append/overwrite/update`、`blocks update`、`databases get`、`files/images *` | 需授权「文档」 |
| 在线 PPT | `slide` | `get`、`pages get/add/addjsx/delete`、`designs get/update`、`images upload` | 需授权「文档」 |
| 待办 | `todo` | `list`、`get`、`create`、`update`、`finish`、`delete` | 需授权「待办」 |
| 日程 | `calendar` | `schedules list/search/get/create/update/cancel`、`schedules free list` | 需授权「日程」 |
| 微盘 | `disk` | `files list/search/get/upload/download/rename`、`folders create` | 需授权「微盘」 |
| 素材 | `media` | `upload`、`download` | 授权文档/微盘/邮件/消息任一项即用 |
| 会议 | `meeting` | `list/search/get/create/update/cancel`、`original get`、`rooms search`、`rooms buildings list` | 需授权「会议」 |
| 通讯录 | `contact` | `users search` | 需授权「通讯录」 |
