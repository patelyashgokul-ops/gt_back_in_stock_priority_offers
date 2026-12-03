import { registry } from '@web/core/registry';
import { fillAddressForm } from '@website_sale/js/tours/tour_utils';

const paymentSteps = () => [
        { content: 'Native checkout and delivery', trigger: 'body[is-ready="true"] a[name="website_sale_main_button"]:not(.disabled)', run: 'click', expectUnloadPage: true },
        { content: 'Choose standard isolated demo payment', trigger: 'input[name="o_payment_radio"][data-provider-code="demo"]', run: 'click' },
        { content: 'Supply synthetic payment details', trigger: '#customer_input', run: 'edit 4242' },
        { content: 'Pay through native Odoo', trigger: 'button[name="o_payment_submit_button"]:not(:disabled)', run: 'click', expectUnloadPage: true },
];
registry.category('web_tour.tours').add('bis_priority_purchase', {
    steps: () => [...paymentSteps(), { content: 'Verified receipt', timeout: 30000, trigger: 'h1:contains("Your priority purchase is complete")' }],
});
registry.category('web_tour.tours').add('bis_ordinary_purchase', {
    steps: () => [...paymentSteps(), { content: 'Native order receipt', timeout: 30000, trigger: 'h3:contains("Thank you for your order")' }],
});
registry.category('web_tour.tours').add('bis_guest_address_purchase', {
    steps: () => [
        ...fillAddressForm({name: 'Verified guest', phone: '+3225550100', email: 'verified@example.com',
            street: '1 Test Road', city: 'Brussels', zip: '1000'}, 'Belgium'),
        ...paymentSteps(),
        { content: 'Verified guest receipt', timeout: 30000, trigger: 'h1:contains("Your priority purchase is complete")' },
    ],
});
