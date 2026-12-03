import { patch } from '@web/core/utils/patch';
import { ProductPage } from '@website_sale/interactions/product_page';

patch(ProductPage.prototype, {
    async _onChangeCombination(ev, parent, combination, attributeValueImages) {
        await super._onChangeCombination(...arguments);
        const card = this.el.querySelector('.gt_bis_product');
        if (!card) return;
        const enabled = Boolean(combination.bis_waitlist && combination.is_combination_possible);
        card.classList.toggle('d-none', !enabled);
        const link = card.querySelector('.gt_bis_join');
        link.href = '/priority-stock/join?product=' + Number(combination.product_id || 0);
        // No native subscriptions are deleted. Outside gated priority mode the
        // native interaction retains its normal behavior.
        if (enabled) {
            for (const id of ['stock_notification_button', 'stock_notification_form', 'stock_notification_success']) {
                const native = this.el.querySelector('#' + id);
                native?.classList.add('d-none');
            }
        }
    },
});
