(function () {
    const $ = (id) => document.getElementById(id);

    function t(key) {
        return window.GsHubPlugin ? GsHubPlugin.t(key) : key;
    }

    function showToast(msg) {
        const el = $("toast");
        el.textContent = msg;
        el.classList.add("show");
        setTimeout(() => el.classList.remove("show"), 2600);
    }

    function applyText() {
        document.title = t("title");
        $("titleText").textContent = t("title");
        $("subtitleText").textContent = t("subtitle");
        $("refreshBtn").textContent = t("actions.refresh");
        $("authSyncBtn").textContent = t("actions.authSync");
        $("doctorBtn").textContent = t("actions.doctor");
        $("botsHeading").textContent = t("sections.bots");
        $("cliHeading").textContent = t("sections.cli");
        $("identitiesHeading").textContent = t("sections.identities");
        $("refreshIdentitiesBtn").textContent = t("actions.refreshIdentities");
        $("capsHeading").textContent = t("sections.capabilities");
        $("probeCapsBtn").textContent = t("actions.probeCaps");
        $("schemaHeading").textContent = t("sections.schema");
        $("loadSchemaBtn").textContent = t("actions.loadSchema");
    }

    function renderBots(bots) {
        $("botsCount").textContent = String(bots.length);
        const box = $("botsList");
        box.innerHTML = "";
        if (!bots.length) {
            const empty = document.createElement("div");
            empty.className = "muted";
            empty.textContent = t("empty.bots");
            box.appendChild(empty);
            return;
        }
        bots.forEach((bot) => {
            const card = document.createElement("div");
            card.className = "bot-card";

            const top = document.createElement("div");
            top.className = "bot-row";
            const name = document.createElement("strong");
            name.textContent = bot.name || bot.route_bot_id;
            const badge = document.createElement("span");
            badge.className = "badge " + (bot.online ? "ok" : bot.kicked ? "warn" : "off");
            badge.textContent = bot.online ? t("state.online") : bot.kicked ? t("state.kicked") : t("state.offline");
            top.appendChild(name);
            top.appendChild(badge);

            const meta = document.createElement("div");
            meta.className = "muted";
            meta.textContent = `${bot.route_bot_id} · ${bot.platform_bot_id} · ${bot.connected_seconds}s`;

            const footer = document.createElement("div");
            footer.className = "bot-row";
            const err = document.createElement("span");
            err.className = "muted";
            err.textContent = bot.last_error || "";
            const btn = document.createElement("button");
            btn.className = "btn";
            btn.type = "button";
            btn.textContent = t("actions.reconnect");
            btn.addEventListener("click", async () => {
                const resp = await GsHubPlugin.api("/api/wxworkuid/reconnect", {
                    method: "POST",
                    body: JSON.stringify({ route_bot_id: bot.route_bot_id, bot_id: bot.bot_id }),
                });
                showToast(resp.msg || t("toast.done"));
                await loadStatus();
            });
            footer.appendChild(err);
            footer.appendChild(btn);

            card.appendChild(top);
            card.appendChild(meta);
            card.appendChild(footer);
            box.appendChild(card);
        });
    }

    function renderCli(cli) {
        const badge = $("cliBadge");
        const ok = cli.installed && cli.auth_status === "authorized";
        badge.className = "badge " + (ok ? "ok" : "warn");
        badge.textContent = ok ? t("state.authorized") : t("state.unauthorized");

        const rows = [
            [t("cli.installed"), cli.installed ? t("state.yes") : t("state.no")],
            [t("cli.version"), cli.version || "-"],
            [t("cli.auth"), cli.auth_status || "-"],
            [t("cli.identity"), cli.identity || "-"],
            [t("cli.ownerUserid"), cli.owner_userid || "-"],
            [t("cli.masterStatus"), cli.owner_in_masters ? t("state.inMasters") : t("state.notInMasters")],
        ];
        const box = $("cliInfo");
        box.innerHTML = "";
        rows.forEach(([k, v]) => {
            const row = document.createElement("div");
            row.className = "kv-row";
            const kEl = document.createElement("span");
            kEl.className = "muted";
            kEl.textContent = k;
            const vEl = document.createElement("span");
            vEl.textContent = v;
            row.appendChild(kEl);
            row.appendChild(vEl);
            box.appendChild(row);
        });
    }

    function renderIdentities(identities) {
        const box = $("identitiesList");
        box.innerHTML = "";
        const users = (identities && identities.recent_users) || [];
        if (!users.length) {
            const empty = document.createElement("div");
            empty.className = "muted";
            empty.textContent = t("empty.identities");
            box.appendChild(empty);
            return;
        }
        users.forEach((u) => {
            const card = document.createElement("div");
            card.className = "bot-card";
            const top = document.createElement("div");
            top.className = "bot-row";
            const title = document.createElement("strong");
            title.textContent = u.display_name || u.user_id;
            const badge = document.createElement("span");
            badge.className = "badge " + (u.is_master ? "ok" : "off");
            badge.textContent = u.is_master ? t("state.inMasters") : u.name_source;
            top.appendChild(title);
            top.appendChild(badge);
            const meta = document.createElement("div");
            meta.className = "muted";
            meta.textContent = `${u.user_id} · ${u.last_chat_type}${u.last_group_name ? " · " + u.last_group_name : ""}`;
            card.appendChild(top);
            card.appendChild(meta);
            box.appendChild(card);
        });
    }

    async function loadStatus() {
        const resp = await GsHubPlugin.api("/api/wxworkuid/status");
        if (resp.status !== 0) {
            showToast(resp.msg || t("toast.failed"));
            return;
        }
        renderBots(resp.data.bots || []);
        renderCli(resp.data.cli || {});
        renderIdentities(resp.data.identities || {});
    }

    async function loadCapabilities() {
        const grid = $("capsGrid");
        grid.textContent = t("state.loading");
        const resp = await GsHubPlugin.api("/api/wxworkuid/capabilities");
        if (resp.status !== 0) {
            grid.textContent = resp.msg || t("toast.failed");
            return;
        }
        grid.innerHTML = "";
        (resp.data.capabilities || []).forEach((item) => {
            const card = document.createElement("div");
            card.className = "cap-item";
            const top = document.createElement("div");
            top.className = "bot-row";
            const title = document.createElement("strong");
            title.textContent = item.title;
            const badge = document.createElement("span");
            const cls = item.status === "authorized" ? "ok" : item.status === "authorized_limited" ? "warn" : "off";
            badge.className = "badge " + cls;
            badge.textContent = item.status;
            top.appendChild(title);
            top.appendChild(badge);
            const detail = document.createElement("div");
            detail.className = "muted";
            detail.textContent = item.detail;
            card.appendChild(top);
            card.appendChild(detail);
            grid.appendChild(card);
        });
    }

    async function loadSchema() {
        const list = $("schemaList");
        list.textContent = t("state.loading");
        const resp = await GsHubPlugin.api("/api/wxworkuid/schema");
        if (resp.status !== 0) {
            list.textContent = resp.msg || t("toast.failed");
            return;
        }
        list.innerHTML = "";
        (resp.data.services || []).forEach((svc) => {
            const card = document.createElement("div");
            card.className = "cap-item";
            const top = document.createElement("div");
            top.className = "bot-row";
            const title = document.createElement("strong");
            title.textContent = svc.name;
            const count = document.createElement("span");
            count.className = "badge";
            count.textContent = String(svc.method_count);
            top.appendChild(title);
            top.appendChild(count);
            const desc = document.createElement("div");
            desc.className = "muted";
            desc.textContent = svc.description || "";
            card.appendChild(top);
            card.appendChild(desc);
            list.appendChild(card);
        });
    }

    GsHubPlugin.ready.then(async () => {
        applyText();
        $("refreshBtn").addEventListener("click", loadStatus);
        $("refreshIdentitiesBtn").addEventListener("click", async () => {
            const resp = await GsHubPlugin.api("/api/wxworkuid/identities/refresh", {
                method: "POST",
                body: JSON.stringify({}),
            });
            showToast(resp.msg || t("toast.done"));
            if (resp.status === 0) {
                renderIdentities(resp.data.identities || {});
            }
        });
        $("probeCapsBtn").addEventListener("click", loadCapabilities);
        $("loadSchemaBtn").addEventListener("click", loadSchema);
        $("authSyncBtn").addEventListener("click", async () => {
            const resp = await GsHubPlugin.api("/api/wxworkuid/cli/auth", {
                method: "POST",
                body: JSON.stringify({}),
            });
            showToast(resp.msg || t("toast.done"));
            await loadStatus();
        });
        $("doctorBtn").addEventListener("click", async () => {
            const resp = await GsHubPlugin.api("/api/wxworkuid/cli/doctor", {
                method: "POST",
                body: JSON.stringify({}),
            });
            const out = $("doctorOut");
            out.hidden = false;
            out.textContent = resp.status === 0 ? resp.data.output : resp.msg;
        });
        await loadStatus();
    });
})();
