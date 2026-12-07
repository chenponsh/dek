# Salesforce 小程序门户接入 DEK

## 目标

Salesforce 是人员身份和权限的唯一来源；DEK 只验证 Salesforce 返回的身份与权限并执行操作。现有钉钉登录继续保留，作为迁移期和应急入口。

## 推荐流程

1. 小程序中的“DEK 知识库”入口打开：
   `https://regkb.chenponai.com/auth/salesforce/start?next=/`
2. DEK 创建一次性、与当前浏览器绑定的 `state`，跳转 Salesforce OAuth/OIDC 授权地址。
3. Salesforce 根据小程序当前用户确认身份和权限，向 DEK 回调地址返回一次性授权码。
4. DEK 后端用 Connected App 客户端密钥兑换访问令牌，并在后端调用 UserInfo；访问令牌不会返回浏览器。
5. DEK 创建现有的安全会话 Cookie，并跳转到最初的本地页面。

审核入口可使用 `next=/review/`，来源维护入口可使用 `next=/review/source-requests`。`next` 只接受本站绝对路径，外部地址会被拒绝。

## Salesforce Connected App

需要提供标准 OAuth 2.0 Authorization Code / OpenID Connect 能力：

- Authorization endpoint
- Token endpoint
- UserInfo endpoint
- Client ID
- Client Secret
- 回调地址：`https://regkb.chenponai.com/auth/salesforce/callback`
- Scope：默认 `openid profile`

UserInfo 必须返回：

```json
{
  "sub": "Salesforce 中稳定且不可复用的人员 ID",
  "name": "显示姓名",
  "dek_permissions": ["KB_READ", "KB_REVIEW"]
}
```

`dek_permissions` 也可为空格分隔字符串；字段名可通过配置修改。未知权限、重复权限、缺少 `KB_READ` 均会拒绝登录。

## 权限编码

- `KB_READ`：查询知识库，也是所有门户用户的基础权限。
- `KB_REVIEW`：审核、拒绝、调整分类、触发同步和发布。
- `KB_SOURCE_MANAGE`：新增来源、查看识别样例、反馈和确认来源。
- `KB_ADMIN`：包含审核和来源维护能力；仍不能绕过内容批准和发布安全门禁。

审核与来源维护彼此独立。Salesforce 用户 ID 在 DEK 内部加 `sf:` 前缀，避免与钉钉企业用户 ID 冲突。

## DEK 配置

以下配置全部存在时才启用入口；缺少任一项时服务拒绝启动，完全未配置时功能保持关闭：

```text
DEK_SF_CLIENT_ID=
DEK_SF_CLIENT_SECRET_FILE=/run/credentials/dek-web.service/salesforce-client-secret
DEK_SF_AUTHORIZE_URL=https://.../services/oauth2/authorize
DEK_SF_TOKEN_URL=https://.../services/oauth2/token
DEK_SF_USERINFO_URL=https://.../services/oauth2/userinfo
DEK_SF_REDIRECT_URI=https://regkb.chenponai.com/auth/salesforce/callback
DEK_SF_PERMISSION_CLAIM=dek_permissions
DEK_SF_SCOPE=openid profile
```

客户端密钥必须通过 systemd credential 提供，不写入仓库或普通环境文件。

迁移期间，本地配置继续支持：

```text
DEK_REVIEWER_IDS=钉钉审核人员ID
DEK_SOURCE_MANAGER_IDS=钉钉来源维护人员ID
```

若暂未配置 `DEK_SOURCE_MANAGER_IDS`，为兼容现网，来源维护名单暂时沿用审核人名单。

## 安全要求

- 只允许 HTTPS、标准 443 端口且不允许 URL 内嵌账号密码。
- OAuth `state` 与发起浏览器绑定，5 分钟过期且只能使用一次。
- Salesforce 授权码和访问令牌不写日志、不写 Cookie、不传给前端。
- 权限只接受固定枚举；前端菜单不可作为权限判断依据。
- 原钉钉登录和 Salesforce 登录最终使用同一种短期、HttpOnly、Secure 会话 Cookie。
- 来源确认仍只进入“待启用”，不会直接写知识库或修改抓取配置。

## 联调验收

至少验证四个测试账号：只读、审核、来源维护、管理员。每个账号都要验证允许操作和越权拒绝；同时验证授权码重放、错误 `state`、权限撤销、会话过期以及钉钉旧入口可用。
