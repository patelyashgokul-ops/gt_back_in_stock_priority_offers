import { Component, onWillStart, proxy, useProps } from "@odoo/owl";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";
import { standardActionServiceProps } from "@web/webclient/actions/action_plugin";
import { _t } from "@web/core/l10n/translation";
import { deserializeDateTime, formatDateTime } from "@web/core/l10n/dates";
import { formatMonetary } from "@web/views/fields/formatters";

export class BisDashboard extends Component {
    static template = "gt_bis.Dashboard";
    props = useProps(standardActionServiceProps);

    setup() {
        this.orm = useService("orm");
        this.action = useService("action");
        this.notification = useService("notification");
        this.state = proxy({ data: null, options: {}, loading: true, error: false });
        this.filters = proxy({ period: "last30" });
        this.icons = { users: "group", ticket: "local_offer", cubes: "inventory_2", "clock-o": "schedule",
            "hourglass-half": "hourglass_top", "check-circle": "check_circle", "calendar-times-o": "event_busy",
            "pie-chart": "pie_chart", money: "payments", "exclamation-triangle": "warning" };
        this.scopeFields = [
            { key: "company_id", label: _t("Company") },
            { key: "website_id", label: _t("Website") },
            { key: "warehouse_id", label: _t("Warehouse") },
            { key: "product_tmpl_id", label: _t("Product template") },
            { key: "product_id", label: _t("Product variant") },
            { key: "categ_id", label: _t("Product category") },
        ];
        this.periods = [
            ["today", _t("Today")], ["last7", _t("Last 7 days")],
            ["last30", _t("Last 30 days")], ["month", _t("This month")],
            ["last_month", _t("Last month")], ["custom", _t("Custom date range")], ["all", _t("All time")],
        ];
        this.series = [
            ["verified", _t("Registrations verified")], ["issued", _t("Offers issued")],
            ["purchased", _t("Purchases completed")], ["expired", _t("Offers expired")], ["declined", _t("Offers declined")],
        ];
        onWillStart(async () => {
            this.state.options = await this.orm.call("gt.bis.dashboard", "get_filter_options", []);
            await this.refresh();
        });
    }

    async refresh() {
        const sequence = this.sequence = (this.sequence || 0) + 1;
        this.state.loading = true;
        this.state.error = false;
        try {
            const data = await this.orm.call("gt.bis.dashboard", "get_dashboard", [JSON.parse(JSON.stringify(this.filters))], {
                context: { tz: luxon.DateTime.local().zoneName },
            });
            if (sequence === this.sequence) {
                this.state.data = data;
            }
        } catch (error) {
            if (sequence === this.sequence) {
                this.state.error = true;
                this.notification.add(_t("Could not load reporting data. Check your selected scope and access permissions."), { type: "danger" });
            }
        } finally {
            if (sequence === this.sequence) {
                this.state.loading = false;
            }
        }
    }

    setScope(key, event) {
        this.filters[key] = event.target.value ? Number(event.target.value) : false;
        if (key === "company_id") {
            this.filters.website_id = false;
            this.filters.warehouse_id = false;
        }
    }

    open(action) { return this.action.doAction(action); }
    record(model, id) {
        return this.open({ type: "ir.actions.act_window", res_model: model, res_id: id, views: [[false, "form"]] });
    }
    date(value) { return value ? formatDateTime(deserializeDateTime(value)) : "—"; }
    money(row) { return formatMonetary(row.amount, { currencyId: row.currency_id }); }
    cardValue(card) {
        if (card.key !== "sales") { return card.value; }
        const sales = this.state.data.sales;
        const values = sales.companies.map((row) => `${row.company}: ${this.money(row)}`).join(" · ");
        return values || (sales.missing_rate_companies.length ? _t("N/A · historical rate missing") : this.money({amount: 0}));
    }
    bar(value, maximum) { return `width:${maximum ? Math.max(0, value / maximum * 100) : 0}%`; }
    get totalOutcomes() { return this.state.data.outcomes.reduce((sum, row) => sum + row.count, 0); }
    get demandMaximum() { return Math.max(0, ...this.state.data.demand.map((row) => row.quantity)); }
    get activityMaximum() { return Math.max(0, ...this.activityDays.flatMap((day) => this.series.map(([key]) => day[key] || 0))); }
    salesMaximum(row) {
        return Math.max(0, ...this.state.data.sales.trend.filter((item) => item.company_id === row.company_id && item.currency_id === row.currency_id).map((item) => item.amount));
    }
    get activityDays() {
        const days = new Map();
        for (const [key] of this.series) {
            for (const row of this.state.data.trends[key]) {
                if (!days.has(row.date)) { days.set(row.date, { date: row.date }); }
                days.get(row.date)[key] = row.count;
            }
        }
        return [...days.values()].sort((a, b) => b.date.localeCompare(a.date)).slice(0, 31);
    }
}

registry.category("actions").add("gt_bis_dashboard", BisDashboard);
