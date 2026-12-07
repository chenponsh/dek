# 微信小程序门户接入 DEK

## 接入流程

1. 已登录的微信小程序向自己的后端申请一个不透明随机授权码。
2. 小程序用 `web-view` 打开：
   `https://regkb.chenponai.com/auth/miniapp#code=授权码&next=%2F`
3. DEK 服务端立即把授权码交给小程序后端兑换身份和权限。
4. 小程序后端必须原子地核销授权码，保证签发后 60 秒失效且只能使用一次。
5. DEK 建立自己的安全会话；手机号不会写入 Cookie、聊天记录或操作记录。

审核入口可把 `next` 设为 `/review/`，来源维护入口可设为 `/review/source-requests`。`next` 只接受本站路径。

## 小程序后端接口

DEK 发起 HTTPS POST，不跟随重定向：

```http
Authorization: Bearer <仅保存在两端服务端的共享密钥>
Content-Type: application/json

{"code":"一次性授权码","audience":"dek"}
```

成功核销后返回：

```json
{
  "phone": "13800138000",
  "name": "张三",
  "permissions": ["KB_READ", "KB_REVIEW"]
}
```

小程序后端负责从其可信身份和权限存储生成响应，不接受前端自报权限。授权码须使用密码学安全随机数，至少 20 个 URL 安全字符；核销、过期判断和“只能使用一次”必须在同一原子操作中完成。失败统一返回非 2xx，响应中不返回敏感详情。

## 权限

- `KB_READ`：查询知识库，所有获准用户的基础权限。
- `KB_REVIEW`：审核、拒绝、调整分类、触发同步和发布。
- `KB_SOURCE_MANAGE`：新增来源、查看识别样例、反馈和确认来源。
- `KB_ADMIN`：包含审核和来源维护能力，但不能绕过内容批准和发布门禁。

审核与来源维护相互独立。DEK 只接受以上固定枚举，未知、重复或缺少 `KB_READ` 都拒绝登录。

## DEK 配置

完全未配置时入口关闭；只配置一部分时服务拒绝启动：

```text
DEK_MINIAPP_EXCHANGE_URL=https://小程序后端/内部接口/dek/code-exchange
DEK_MINIAPP_EXCHANGE_SECRET_FILE=/run/credentials/dek-web.service/miniapp-exchange-secret
DEK_MINIAPP_AUDIENCE=dek
```

共享密钥必须由 systemd credential 提供，不写入仓库或普通环境文件。兑换地址只允许 HTTPS 443、不得含账号密码、查询参数或片段。

## 安全与验收

- 授权码放在 URL `#` 片段中，由同源过渡页通过 POST 提交；它不会进入 Nginx 请求日志或 Referer。URL 中不放小程序登录 token、手机号或权限。
- DEK 和小程序后端都不记录授权码、手机号或共享密钥。
- 手机号仅在内存中生成不可逆的内部用户标识；姓名和权限进入 8 小时 DEK 会话。
- 菜单隐藏不能代替服务端鉴权；每个业务接口仍校验具体权限。
- 至少验证只读、审核、来源维护、管理员四类账号，以及授权码重放、过期、权限撤销、未知权限和越权操作。
- 电脑端现有钉钉登录暂时保留，后续可独立决定登录方式。
