import { registry } from "@web/core/registry";

registry.category("web_tour.tours").add("bis_dashboard_company_switch", {
    steps: () => [
        { content: "Initial authorized company demand", trigger: ".gt_bis_dashboard [data-kpi=waiting] strong:contains('1')" },
        { content: "Open native company switcher", trigger: "button.o_switch_company_menu", run: "click" },
        { content: "Activate authorized Company B", trigger: ".o_switch_company_item:contains('BIS Company B') .log_into", run: "click", expectUnloadPage: true },
        { content: "Reload dashboard in Company B", trigger: ".gt_bis_dashboard [data-kpi=waiting] strong:contains('0')",
            run() {
                const company = document.querySelector('.gt_bis_dashboard select[name=company_id]');
                if (!company.textContent.includes('BIS Company B') || company.options.length !== 2) {
                    throw new Error('Company filter did not follow the active company');
                }
            } },
    ],
});
