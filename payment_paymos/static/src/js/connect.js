import { Component, onMounted, onWillDestroy, signal, t, useProps, xml } from "@odoo/owl";
import { browser } from "@web/core/browser/browser";
import { Dialog } from "@web/core/dialog/dialog";
import { _t } from "@web/core/l10n/translation";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";


class PaymosConnectDialog extends Component {
    static components = { Dialog };
    static template = xml`
        <Dialog title="this.title" size="'md'">
            <p t-out="this.status()" role="status" aria-live="polite"/>
            <div t-if="this.pending()">
                <p>Enter this user code if Paymos asks for it.</p>
                <p><code class="fs-5" t-out="this.props.userCode"/></p>
                <a t-att-href="this.props.verificationUrl" target="_blank"
                   rel="noopener noreferrer" class="btn btn-primary">Open Paymos</a>
            </div>
            <t t-set-slot="footer">
                <button type="button" class="btn btn-secondary" t-on-click="() => this.props.close()">Close</button>
            </t>
        </Dialog>
    `;
    props = useProps({
        close: t.function(),
        providerId: t.number(),
        flowId: t.string(),
        userCode: t.string(),
        verificationUrl: t.string(),
        retryAfter: t.number(),
    });

    setup() {
        this.orm = useService("orm");
        this.action = useService("action");
        this.notification = useService("notification");
        this.title = _t("Connect Paymos");
        this.status = signal(_t("Approve this Odoo store in Paymos. This window checks for approval automatically."));
        this.pending = signal(true);
        this.alive = true;
        this.timer = null;
        onMounted(() => this.schedule(this.props.retryAfter));
        onWillDestroy(() => {
            this.alive = false;
            browser.clearTimeout(this.timer);
        });
    }

    schedule(seconds) {
        if (!this.alive) {
            return;
        }
        const delay = Math.max(1, Math.min(60, Number(seconds) || 5));
        this.timer = browser.setTimeout(() => this.poll(), delay * 1000);
    }

    async poll() {
        if (!this.alive) {
            return;
        }
        try {
            const result = await this.orm.call("payment.provider", "action_paymos_poll", [
                [this.props.providerId],
                this.props.flowId,
            ]);
            if (!this.alive) {
                return;
            }
            if (result.status === "waiting") {
                this.schedule(result.retry_after);
                return;
            }
            if (result.status === "connected") {
                this.notification.add(_t("Paymos is connected in Sandbox. Publish it to accept test payments."), {
                    type: "success",
                });
                await this.action.doAction({ type: "ir.actions.client", tag: "soft_reload" });
                if (!this.alive) {
                    return;
                }
                this.props.close();
                return;
            }
            const messages = {
                conflict: _t("This website is already linked to a different Paymos project."),
                denied: _t("The Paymos authorization was denied."),
                expired: _t("The Paymos authorization expired. Start Connect again."),
            };
            this.status.set(messages[result.status] || _t("Paymos could not verify this connection."));
        } catch {
            if (!this.alive) {
                return;
            }
            this.status.set(_t("Paymos could not verify this connection. Start Connect again."));
        }
        if (this.alive) {
            this.pending.set(false);
        }
    }
}


function resolveService(env, name) {
    if (env && env.services && env.services[name]) {
        return env.services[name];
    }
    return useService(name);
}


function openPaymosConnect(firstArg, secondArg) {
    const isEnvActionPair = Boolean(
        firstArg && typeof firstArg === "object" && !("params" in firstArg)
        && secondArg && typeof secondArg === "object"
        && ("params" in secondArg || "tag" in secondArg || "type" in secondArg)
    );
    const env = isEnvActionPair ? firstArg : firstArg?.env;
    const action = isEnvActionPair ? secondArg : firstArg;
    const notification = resolveService(env, "notification");
    const dialog = resolveService(env, "dialog");
    const params = action && typeof action === "object" ? action.params : null;
    if (!params || typeof params !== "object") {
        notification.add(_t("Paymos returned an invalid approval URL."), { type: "danger" });
        return;
    }
    const { provider_id, flow_id, user_code, verification_url, approval_origin, retry_after } = params;
    let approval;
    try {
        approval = new URL(verification_url);
    } catch {
        notification.add(_t("Paymos returned an invalid approval URL."), { type: "danger" });
        return;
    }
    if (
        approval.origin !== approval_origin ||
        approval.protocol !== "https:" ||
        approval.pathname !== "/connect/cms/verify" ||
        approval.username || approval.password || approval.hash
    ) {
        notification.add(_t("Paymos returned an invalid approval URL."), { type: "danger" });
        return;
    }
    dialog.add(PaymosConnectDialog, {
        providerId: provider_id,
        flowId: flow_id,
        userCode: user_code,
        verificationUrl: verification_url,
        retryAfter: retry_after,
    });
}

registry.category("actions").add("payment_paymos.connect", openPaymosConnect);
