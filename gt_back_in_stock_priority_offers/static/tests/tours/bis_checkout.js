import { registry } from '@web/core/registry';

registry.category('web_tour.tours').add('bis_priority_purchase', {
    steps: () => [
        { content: 'Native checkout and delivery', trigger: 'body[is-ready="true"] a[name="website_sale_main_button"]:not(.disabled)', run: 'click', expectUnloadPage: true },
        { content: 'Choose standard isolated demo payment', trigger: 'input[name="o_payment_radio"][data-provider-code="demo"]', run: 'click' },
        { content: 'Supply synthetic payment details', trigger: '#customer_input', run: 'edit 4242' },
        { content: 'Pay through native Odoo', trigger: 'button[name="o_payment_submit_button"]:not(:disabled)', run: 'click', expectUnloadPage: true },
        { content: 'Verified receipt', trigger: 'h1:contains("Your priority purchase is complete")' },
    ],
});
