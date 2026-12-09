from markupsafe import Markup

from odoo import api, fields, models, _
from odoo.exceptions import UserError, ValidationError
from odoo.tools.float_utils import float_compare


class WorkshopCategoryPricing(models.Model):
    _name = 'yt.workshop.category.pricing'
    _description = 'Workshop cost-plus pricing policy'
    _order = 'company_id, sequence, id'

    sequence = fields.Integer(default=10)
    active = fields.Boolean(default=True)
    company_id = fields.Many2one('res.company', required=True, default=lambda self: self.env.company)
    category_id = fields.Many2one('product.category', string='فئة المنتج القديمة', ondelete='restrict')
    category_scope = fields.Selection([('all', 'كل الفئات'), ('selected', 'فئات محددة')],
                                      default='all', required=True, string='نطاق الفئات')
    category_ids = fields.Many2many('product.category', string='فئات المنتجات')
    customer_scope = fields.Selection([('all', 'جميع العملاء'), ('selected', 'عملاء محددون')],
                                      default='all', required=True, string='نطاق العملاء')
    partner_ids = fields.Many2many('res.partner', string='العملاء المشمولون')
    markup_percent = fields.Float(string='نسبة السياسة القديمة (%)', default=0.0)
    tier_ids = fields.One2many('yt.workshop.pricing.tier', 'policy_id', string='شرائح التكلفة',
                              default=lambda self: [
                                  (0, 0, {'min_cost': 1, 'max_cost': 999, 'individual_percent': 20, 'company_percent': 20}),
                                  (0, 0, {'min_cost': 1000, 'max_cost': 9999, 'individual_percent': 15, 'company_percent': 15}),
                                  (0, 0, {'min_cost': 10000, 'max_cost': 0, 'individual_percent': 10, 'company_percent': 10}),
                              ])
    name = fields.Char(compute='_compute_name')

    @api.depends('category_scope', 'category_ids', 'customer_scope')
    def _compute_name(self):
        for rec in self:
            rec.name = _('سياسة تسعير - %s - %s') % (
                dict(self._fields['category_scope'].selection).get(rec.category_scope, ''),
                dict(self._fields['customer_scope'].selection).get(rec.customer_scope, ''))

    def _effective_categories(self):
        self.ensure_one()
        if self.category_scope == 'selected':
            return self.category_ids | self.category_id
        # Existing policies with a category remain restricted to that category.
        return self.category_id if self.category_id and not self.category_ids else self.env['product.category']

    @api.constrains('category_scope', 'category_ids', 'category_id', 'customer_scope',
                    'partner_ids', 'company_id', 'active', 'tier_ids')
    def _check_policy(self):
        for rec in self:
            if rec.category_scope == 'selected' and not rec._effective_categories():
                raise ValidationError(_('حدد فئة منتج واحدة على الأقل.'))
            if rec.customer_scope == 'selected' and not rec.partner_ids:
                raise ValidationError(_('حدد العملاء المشمولين في سياسة التسعير.'))
            if not rec.active:
                continue
            others = self.search([('id', '!=', rec.id), ('active', '=', True),
                                  ('company_id', '=', rec.company_id.id),
                                  ('customer_scope', '=', rec.customer_scope)])
            for other in others:
                cats_a, cats_b = rec._effective_categories(), other._effective_categories()
                if cats_a and cats_b and not (cats_a & cats_b):
                    continue
                if rec.customer_scope == 'selected':
                    a = set(rec.partner_ids.mapped('commercial_partner_id').ids)
                    b = set(other.partner_ids.mapped('commercial_partner_id').ids)
                    if not a.intersection(b):
                        continue
                raise ValidationError(_('توجد سياسة نشطة متعارضة لنفس نطاق العملاء والفئات والشركة: %s') % other.display_name)

    @api.model
    def price_for_product(self, product, partner, company):
        if not product or not company:
            return 0.0, self.browse()
        cost = product.with_company(company).standard_price
        if cost <= 0:
            return product.with_company(company).lst_price, self.browse()
        commercial = partner.commercial_partner_id if partner else self.env['res.partner']
        policies = self.search([('active', '=', True), ('company_id', '=', company.id)])
        applicable = policies.filtered(lambda p:
            (not p._effective_categories() or product.categ_id in p._effective_categories())
            and (p.customer_scope == 'all' or (
                commercial and any(x.commercial_partner_id == commercial for x in p.partner_ids))))
        applicable = applicable.sorted(key=lambda p: (
            p.customer_scope != 'selected', not bool(p._effective_categories()), p.sequence, p.id))
        for policy in applicable:
            rate = policy._rate_for_cost(cost, bool(commercial.is_company) if commercial else False)
            if rate is not None:
                return company.currency_id.round(cost * (1.0 + rate / 100.0)), policy
        return product.with_company(company).lst_price, self.browse()

    def _rate_for_cost(self, cost, is_company):
        self.ensure_one()
        if not self.tier_ids:
            return self.markup_percent  # Preserve policies created before the upgrade.
        tiers = self.tier_ids.filtered(lambda t: cost >= t.min_cost and (not t.max_cost or cost <= t.max_cost))
        if not tiers:
            return None
        tier = tiers.sorted(key=lambda t: (t.min_cost, t.id))[0]
        return tier.company_percent if is_company else tier.individual_percent


class WorkshopPricingTier(models.Model):
    _name = 'yt.workshop.pricing.tier'
    _description = 'Workshop cost pricing tier'
    _order = 'min_cost, id'

    policy_id = fields.Many2one('yt.workshop.category.pricing', required=True, ondelete='cascade')
    min_cost = fields.Float(string='من تكلفة', required=True)
    max_cost = fields.Float(string='إلى تكلفة (صفر = بلا حد)', default=0)
    individual_percent = fields.Float(string='نسبة الأفراد %', required=True)
    company_percent = fields.Float(string='نسبة الشركات %', required=True)

    @api.constrains('min_cost', 'max_cost', 'individual_percent', 'company_percent', 'policy_id')
    def _check_tiers(self):
        for tier in self:
            if tier.min_cost < 0 or tier.max_cost < 0 or (tier.max_cost and tier.max_cost < tier.min_cost):
                raise ValidationError(_('حدود شريحة التكلفة غير صحيحة.'))
            if tier.individual_percent < 0 or tier.company_percent < 0:
                raise ValidationError(_('نسبة الزيادة لا يمكن أن تكون سالبة.'))
            for other in tier.policy_id.tier_ids - tier:
                if tier.min_cost <= (other.max_cost or float('inf')) and other.min_cost <= (tier.max_cost or float('inf')):
                    raise ValidationError(_('لا يمكن تداخل شرائح التكلفة في السياسة نفسها.'))


class WorkshopSaleLine(models.Model):
    _name = 'yt.reception.sale.line'
    _description = 'Workshop billable service or spare part'
    _order = 'sequence, id'

    sequence = fields.Integer(default=10)
    inspection_category_id = fields.Many2one('yt.inspection.category', string='تصنيف الفحص', readonly=True, copy=False, ondelete='restrict')
    order_id = fields.Many2one('yt.reception.order', required=True, ondelete='cascade')
    company_id = fields.Many2one(related='order_id.company_id', store=True)
    product_id = fields.Many2one('product.product', required=True, domain="[('sale_ok','=',True)]")
    name = fields.Char(required=True)
    product_uom_qty = fields.Float(string='الكمية', default=1, required=True, digits='Product Unit of Measure')
    price_unit = fields.Float(string='سعر الوحدة', digits='Product Price')
    technician_ids = fields.Many2many(
        'hr.employee', 'yt_workshop_sale_line_technician_rel', 'line_id', 'employee_id',
        string='الفنيون', domain="[('is_workshop_technician', '=', True), ('company_id', '=', company_id)]")
    execution_done = fields.Boolean(string='أنجز الفنيون العمل', default=False, copy=False)
    pricing_policy_id = fields.Many2one('yt.workshop.category.pricing', string='سياسة التسعير', readonly=True, copy=False)
    pricing_source = fields.Char(string='مصدر السعر', compute='_compute_pricing_source')
    applied_cost = fields.Float(string='التكلفة عند التسعير', readonly=True, copy=False)
    applied_markup = fields.Float(string='النسبة عند التسعير %', readonly=True, copy=False)

    @api.depends('pricing_policy_id', 'applied_markup')
    def _compute_pricing_source(self):
        for line in self:
            line.pricing_source = (
                _('التكلفة + %s%% حسب سياسة الفئة') % line.applied_markup
                if line.pricing_policy_id else _('السعر الافتراضي للمنتج'))

    def _apply_category_price(self):
        for line in self:
            if not line.product_id:
                continue
            company = line.order_id.company_id or self.env.company
            partner = line.order_id.partner_id
            price, policy = self.env['yt.workshop.category.pricing'].price_for_product(
                line.product_id, partner, company)
            line.price_unit = price
            line.pricing_policy_id = policy.id if policy else False
            cost = line.product_id.with_company(company).standard_price
            line.applied_cost = cost if policy else 0.0
            line.applied_markup = policy._rate_for_cost(cost, bool(partner.commercial_partner_id.is_company)) if policy else 0.0

    available_qty = fields.Float(string='المتاح بالموقع', compute='_compute_available_qty', digits='Product Unit of Measure')
    sale_line_id = fields.Many2one('sale.order.line', readonly=True, copy=False)
    line_subtotal = fields.Float(string='الإجمالي', compute='_compute_line_subtotal', digits='Product Price')

    @api.depends('product_uom_qty', 'price_unit')
    def _compute_line_subtotal(self):
        for line in self:
            line.line_subtotal = line.product_uom_qty * line.price_unit

    @api.onchange('product_id')
    def _onchange_product_id(self):
        for line in self:
            if line.product_id:
                line.name = line.product_id.display_name
                if line.product_id.type != 'service':
                    line._apply_category_price()
                else:
                    line.price_unit = line.product_id.lst_price
                    line.pricing_policy_id = False

    @api.model_create_multi
    def create(self, vals_list):
        order_ids = {vals.get('order_id') for vals in vals_list if vals.get('order_id')}
        orders = self.env['yt.reception.order'].browse(list(order_ids))
        for order in orders:
            if order.state != 'draft':
                raise UserError(_('لا يمكن إضافة خدمات أو قطع غيار إلا في حالة المسودة.'))
        for vals in vals_list:
            if vals.get('product_id') and 'price_unit' not in vals:
                order = self.env['yt.reception.order'].browse(vals.get('order_id'))
                product = self.env['product.product'].browse(vals['product_id'])
                company = order.company_id or self.env.company
                price, policy = (product.lst_price, self.env['yt.workshop.category.pricing']) if product.type == 'service' else self.env['yt.workshop.category.pricing'].price_for_product(
                    product, order.partner_id, company)
                vals['price_unit'] = price
                vals['pricing_policy_id'] = policy.id if policy else False
                cost = product.with_company(company).standard_price
                vals['applied_cost'] = cost if policy else 0.0
                vals['applied_markup'] = policy._rate_for_cost(cost, bool(order.partner_id.commercial_partner_id.is_company)) if policy else 0.0
        return super().create(vals_list)

    def write(self, vals):
        protected_fields = {
            'order_id', 'product_id', 'name', 'product_uom_qty',
            'price_unit', 'technician_ids', 'sequence',
        }
        if protected_fields.intersection(vals):
            for line in self:
                if line.order_id.state != 'draft':
                    raise UserError(_('لا يمكن تعديل بيانات الخدمات أو قطع الغيار بعد اعتماد أمر العمل.'))
        return super().write(vals)

    def unlink(self):
        for line in self:
            if line.order_id.state != 'draft':
                raise UserError(_('لا يمكن حذف الخدمات أو قطع الغيار بعد اعتماد أمر العمل.'))
        return super().unlink()

    @api.constrains('technician_ids', 'company_id')
    def _check_technicians(self):
        for line in self:
            if any(not tech.is_workshop_technician or tech.company_id != line.company_id
                   for tech in line.technician_ids):
                raise ValidationError(_('اختر فنيين معتمدين من نفس شركة أمر العمل.'))

    @api.depends('product_id', 'order_id.location_id', 'order_id.company_id')
    def _compute_available_qty(self):
        for line in self:
            line.available_qty = 0.0
            if line.product_id and line.order_id.location_id and line.product_id.type == 'product':
                line.available_qty = line.order_id._available_at_workshop_location(line.product_id)

    @api.constrains('product_uom_qty', 'price_unit')
    def _check_values(self):
        for line in self:
            if line.product_uom_qty <= 0 or line.price_unit < 0:
                raise ValidationError(_('الكمية يجب أن تكون موجبة والسعر غير سالب.'))


class WorkshopSale(models.Model):
    _inherit = 'yt.reception.order'

    @api.onchange('partner_id')
    def _onchange_workshop_partner_pricing(self):
        for order in self:
            for line in order.sale_line_ids:
                if line.product_id and line.product_id.type != 'service':
                    line._apply_category_price()

    @api.model
    def _workshop_default_sale_tax(self, company):
        settings = self.env['yt.workshop.finance.settings'].sudo().search(
            [('company_id', '=', company.id)], limit=1)
        return settings.tax_id if settings.tax_id and settings.tax_id.company_id == company else self.env['account.tax']

    workshop_tax_id = fields.Many2one(
        'account.tax', string='ضريبة المبيعات لأمر العمل',
        domain="[('type_tax_use','=','sale'),('company_id','=',company_id)]",
        default=lambda self: self._workshop_default_sale_tax(self.env.company),
        help='تُختار تلقائياً من التهيئة المالية للورشة، ويمكن تغييرها بالصلاحية قبل الفوترة.')

    @api.onchange('company_id')
    def _onchange_workshop_sale_tax_company(self):
        for order in self:
            if order.company_id and not order.sale_order_id:
                order.workshop_tax_id = order._workshop_default_sale_tax(order.company_id)


    @api.constrains('workshop_tax_id', 'company_id')
    def _check_workshop_tax_company(self):
        for order in self:
            if order.workshop_tax_id and (
                    order.workshop_tax_id.company_id != order.company_id
                    or order.workshop_tax_id.type_tax_use != 'sale'):
                raise ValidationError(_('ضريبة أمر العمل يجب أن تكون ضريبة مبيعات تابعة لنفس الشركة.'))

    def write(self, vals):
        if 'workshop_tax_id' in vals:
            if not self.env.user.has_group('yousentech_car_maintain.group_workshop_change_sale_tax'):
                raise UserError(_('ليس لديك صلاحية تغيير ضريبة أمر العمل.'))
            for order in self:
                if order.sale_order_id or order.previous_sale_order_ids or order._workshop_financial_documents():
                    raise UserError(_('لا يمكن تغيير الضريبة بعد إنشاء مستندات البيع أو الفواتير.'))
                if not vals['workshop_tax_id'] and order._workshop_default_sale_tax(order.company_id):
                    raise ValidationError(_('ضريبة المبيعات مطلوبة حسب إعدادات الورشة، اختر ضريبة بديلة بدلاً من إفراغ الحقل.'))
                if vals['workshop_tax_id']:
                    tax = self.env['account.tax'].browse(vals['workshop_tax_id']).exists()
                    if not tax or tax.type_tax_use != 'sale' or tax.company_id != order.company_id:
                        raise ValidationError(_('اختر ضريبة مبيعات تابعة لنفس شركة أمر العمل.'))
        return super().write(vals)

    def action_edit_workshop_vehicle(self):
        self.ensure_one()
        self.check_access_rights('read')
        self.check_access_rule('read')
        if not self.env.user.has_group('yousentech_car_maintain.group_workshop_edit_vehicle'):
            raise UserError(_('ليس لديك صلاحية تعديل بيانات السيارة من أمر العمل.'))
        if not self.vehicle_id:
            raise UserError(_('اختر سيارة أولاً.'))
        self.vehicle_id.check_access_rights('write')
        self.vehicle_id.check_access_rule('write')
        return {
            'type': 'ir.actions.act_window',
            'name': _('تصحيح بيانات السيارة'),
            'res_model': 'yt.reception.vehicle',
            'view_mode': 'form',
            'views': [(self.env.ref('yousentech_car_maintain.view_workshop_customer_vehicle_form').id, 'form')],
            'res_id': self.vehicle_id.id,
            'target': 'new',
            'context': dict(self.env.context, form_view_initial_mode='edit'),
        }

    workshop_approved = fields.Boolean(string='أمر العمل معتمد', readonly=True, copy=False, tracking=True)

    finance_invoice_ids = fields.Many2many(
        'account.move', compute='_compute_workshop_finance',
        string='الفواتير والإشعارات الدائنة')
    finance_payment_ids = fields.Many2many(
        'account.payment', compute='_compute_workshop_finance',
        string='الدفعات')
    finance_invoiced = fields.Monetary(compute='_compute_workshop_finance', currency_field='currency_id')
    finance_credited = fields.Monetary(compute='_compute_workshop_finance', currency_field='currency_id')
    finance_received = fields.Monetary(compute='_compute_workshop_finance', currency_field='currency_id')
    finance_refunded = fields.Monetary(compute='_compute_workshop_finance', currency_field='currency_id')
    finance_due = fields.Monetary(compute='_compute_workshop_finance', currency_field='currency_id')
    finance_to_refund = fields.Monetary(compute='_compute_workshop_finance', currency_field='currency_id')
    cancel_reason = fields.Text(string='سبب الإلغاء', readonly=True, copy=False)

    def _workshop_financial_documents(self):
        self.ensure_one()
        sales = self.sale_order_id | self.previous_sale_order_ids
        invoices = sales.mapped('invoice_ids').filtered(
            lambda move: move.move_type in ('out_invoice', 'out_refund'))
        refunds = self.env['account.move'].search([
            ('reversed_entry_id', 'in', invoices.filtered(
                lambda move: move.move_type == 'out_invoice').ids),
            ('move_type', '=', 'out_refund'),
            ('company_id', '=', self.company_id.id),
        ]) if invoices else self.env['account.move']
        return invoices | refunds

    def _workshop_current_documents(self):
        self.ensure_one()
        invoices = self.sale_order_id.invoice_ids.filtered(
            lambda move: move.move_type in ('out_invoice', 'out_refund'))
        refunds = self._workshop_financial_documents().filtered(
            lambda move: move.move_type == 'out_refund'
            and move.reversed_entry_id in invoices)
        return invoices | refunds

    def _workshop_invoice_requires_full_payment(self):
        self.ensure_one()
        settings = self.env['yt.workshop.finance.settings'].sudo().search(
            [('company_id', '=', self.company_id.id)], limit=1)
        # Partner payment nature comes from yousentech_invoicing_partners.
        # Credit is an explicit customer-level exception to the prepayment policy.
        if self.partner_id.pay_type == 'credit':
            return False
        # Cash customers retain the company's prepayment policy.
        return settings.require_full_payment_before_invoice if settings else True

    def _workshop_can_start_new_billing_cycle(self):
        self.ensure_one()
        if self.state not in ('approved', 'in_progress', 'done') or not self.workshop_approved:
            return False
        if (self._workshop_invoice_requires_full_payment()
                and not self.currency_id.is_zero(self._workshop_remaining_to_collect())):
            return False
        if not self.sale_order_id:
            return True
        # A fully credited and reconciled invoice does not cancel its sale order.
        # Never create a second commercial cycle while the linked SO is active.
        if self.sale_order_id.state != 'cancel':
            return False
        current = self._workshop_current_documents()
        if not current or current.filtered(lambda m: m.state == 'draft'):
            return False
        posted = current.filtered(lambda m: m.state == 'posted')
        invoiced = sum(posted.filtered(lambda m: m.move_type == 'out_invoice').mapped('amount_total'))
        credited = sum(posted.filtered(lambda m: m.move_type == 'out_refund').mapped('amount_total'))
        if self.currency_id.is_zero(invoiced) or not self.currency_id.is_zero(invoiced - credited):
            return False
        if posted.filtered(lambda m: not self.currency_id.is_zero(m.amount_residual)):
            return False
        self._compute_workshop_finance()
        if not self.currency_id.is_zero(self.finance_received - self.finance_refunded):
            return False
        if self._workshop_has_unreturned_delivery(self.sale_order_id):
            return False
        return True

    def _workshop_has_unreturned_delivery(self, sale):
        """True when the sale order still has delivered quantities not brought back by a done return
        (net of done moves to and from the customer location, per product)."""
        moves = sale.picking_ids.filtered(lambda p: p.state == 'done').mapped('move_ids').filtered(
            lambda m: m.state == 'done')
        net = {}
        for move in moves:
            if move.location_dest_id.usage == 'customer':
                sign = 1
            elif move.location_id.usage == 'customer':
                sign = -1
            else:
                continue
            net[move.product_id] = net.get(move.product_id, 0.0) + sign * move.product_qty
        return any(
            qty > (product.uom_id.rounding or 0.0) / 2 for product, qty in net.items())

    @api.depends('sale_order_id.invoice_ids', 'advance_payment_ids',
                 'advance_payment_ids.state', 'advance_payment_ids.amount')
    def _compute_workshop_finance(self):
        for order in self:
            moves = order._workshop_financial_documents()
            posted = moves.filtered(lambda move: move.state == 'posted')
            payments = order.advance_payment_ids
            for move in posted:
                payments |= move._get_reconciled_payments()
            payments = payments.filtered(
                lambda p: p.state == 'posted' and p.company_id == order.company_id
                and p.partner_id == order.partner_id)
            received = sum(
                p.currency_id._convert(p.amount, order.currency_id,
                    order.company_id, p.date)
                for p in payments.filtered(lambda p: p.payment_type == 'inbound'))
            refunded = sum(
                p.currency_id._convert(p.amount, order.currency_id,
                    order.company_id, p.date)
                for p in payments.filtered(lambda p: p.payment_type == 'outbound'))
            invoiced = sum(posted.filtered(
                lambda move: move.move_type == 'out_invoice').mapped('amount_total'))
            credited = sum(posted.filtered(
                lambda move: move.move_type == 'out_refund').mapped('amount_total'))
            balance = invoiced - credited - received + refunded
            order.finance_invoice_ids = moves
            order.finance_payment_ids = payments
            order.finance_invoiced = invoiced
            order.finance_credited = credited
            order.finance_received = received
            order.finance_refunded = refunded
            order.finance_due = max(balance, 0)
            order.finance_to_refund = max(-balance, 0)

    def _check_finance_before_cancel(self):
        for order in self:
            moves = order._workshop_financial_documents()
            if moves.filtered(lambda move: move.state == 'draft'):
                raise UserError(_('لا يمكن إلغاء أمر العمل مع وجود فاتورة أو إشعار دائن مسودة. عالج المستندات أولاً.'))
            order._compute_workshop_finance()
            if not order.currency_id.is_zero(order.finance_invoiced - order.finance_credited):
                raise UserError(_('لا يمكن الإلغاء قبل معالجة صافي الفواتير بإشعارات دائنة.'))
            if not order.currency_id.is_zero(order.finance_received - order.finance_refunded):
                raise UserError(_('لا يمكن الإلغاء قبل رد كامل المبالغ المقبوضة من العميل.'))
            unsettled = moves.filtered(
                lambda move: move.state == 'posted'
                and not order.currency_id.is_zero(move.amount_residual))
            if unsettled:
                raise UserError(_('يجب تسوية الفواتير والإشعارات الدائنة المرحلة قبل الإلغاء.'))
            if order.sale_order_id and order._workshop_has_unreturned_delivery(order.sale_order_id):
                raise UserError(_('يوجد صرف مخزني منفذ؛ عالج مرتجع المخزون قبل إلغاء أمر العمل.'))

    def _check_completed_cancel_permission(self):
        if not self.env.user.has_group('yousentech_car_maintain.group_workshop_cancel_completed'):
            raise UserError(_('ليس لديك صلاحية إلغاء أمر عمل مكتمل.'))
        for order in self:
            if order.state != 'done':
                raise UserError(_('إلغاء أمر العمل متاح بعد الاكتمال فقط.'))

    def action_cancel(self):
        self.check_access_rights('write')
        self.check_access_rule('write')
        self._check_completed_cancel_permission()
        for order in self:
            order._check_finance_before_cancel()
        return {
            'type': 'ir.actions.act_window',
            'name': _('إلغاء أمر العمل'),
            'res_model': 'yt.workshop.cancel.wizard',
            'view_mode': 'form',
            'target': 'new',
            'context': {'default_order_id': self.ensure_one().id},
        }

    def action_reopen_workshop(self):
        for order in self:
            if order.state != 'cancelled':
                raise UserError(_('إعادة الفتح متاحة لأوامر العمل الملغاة فقط.'))
            order._check_finance_before_cancel()
            order.write({'state': 'draft', 'workshop_approved': False})
            order.message_post(body=_('تمت إعادة فتح أمر العمل كمسودة مع الاحتفاظ بالمستندات المالية السابقة.'))
        return True

    def action_create_workshop_credit_note(self):
        self.ensure_one()
        invoices = self._workshop_financial_documents().filtered(
            lambda move: move.move_type == 'out_invoice' and move.state == 'posted')
        if not invoices:
            raise UserError(_('لا توجد فاتورة مرحلة لإنشاء إشعار دائن.'))
        return {
            'type': 'ir.actions.act_window',
            'name': _('إنشاء إشعار دائن'),
            'res_model': 'account.move.reversal',
            'view_mode': 'form',
            'target': 'new',
            'context': {'active_model': 'account.move', 'active_ids': invoices.ids,
                        'default_reason': _('تسوية أمر العمل %s') % self.name},
        }

    def action_revoke_workshop_approval(self):
        self.check_access_rights('write')
        self.check_access_rule('write')
        if not self.env.user.has_group('yousentech_car_maintain.group_workshop_revoke_approval'):
            raise UserError(_('ليس لديك صلاحية إلغاء اعتماد أمر العمل.'))
        for order in self:
            if order.state != 'approved' or not order.workshop_approved:
                raise UserError(_('إلغاء الاعتماد متاح للأمر المعتمد الذي لم يبدأ تنفيذه فقط.'))
            if order.sale_order_id or order.previous_sale_order_ids:
                raise UserError(_('لا يمكن إلغاء الاعتماد مع وجود أمر بيع مرتبط أو سابق.'))
            if order._workshop_financial_documents() or order.advance_payment_ids:
                raise UserError(_('لا يمكن إلغاء الاعتماد مع وجود فواتير أو دفعات مرتبطة.'))
            order.write({'state': 'draft', 'workshop_approved': False})
            order.message_post(body=_('تم إلغاء اعتماد أمر العمل وإعادته إلى مسودة.'))
        return True

    def _check_zero_price_permissions(self):
        for order in self:
            for line in order.sale_line_ids:
                if not line.product_id or not order.currency_id.is_zero(line.price_unit):
                    continue
                service = line.product_id.type == 'service'
                group = ('yousentech_car_maintain.group_workshop_zero_service'
                         if service else 'yousentech_car_maintain.group_workshop_zero_part')
                if not self.env.user.has_group(group):
                    raise UserError(_('لا تملك صلاحية بيع %s بسعر صفر: %s. يرجى تعديل السعر أو طلب الصلاحية.') %
                                    (_('الخدمة') if service else _('قطعة الغيار'), line.product_id.display_name))

    can_return_to_draft = fields.Boolean(
        string='يمكن إرجاع أمر العمل للمسودة',
        compute='_compute_can_return_to_draft')

    @api.depends('state', 'workshop_approved', 'sale_order_id',
                 'sale_order_id.invoice_ids', 'sale_order_id.invoice_ids.move_type',
                 'sale_order_id.invoice_ids.state')
    def _compute_can_return_to_draft(self):
        allowed = self.env.user.has_group('yousentech_car_maintain.group_workshop_return_to_draft')
        for order in self:
            order.can_return_to_draft = bool(
                allowed and order.state in ('approved', 'in_progress', 'done')
                and order.workshop_approved and not order._workshop_return_to_draft_blocker())

    def _workshop_return_to_draft_blocker(self):
        """Reason the order cannot go back to draft, or False.
        Draft invoices/credit notes are cancelled by the action. A posted invoice is only
        accepted when it is fully credited by posted credit notes with nothing left open."""
        self.ensure_one()
        current = self._workshop_current_documents()
        posted = current.filtered(lambda m: m.state == 'posted')
        if not posted:
            return False
        invoiced = sum(posted.filtered(lambda m: m.move_type == 'out_invoice').mapped('amount_total'))
        credited = sum(posted.filtered(lambda m: m.move_type == 'out_refund').mapped('amount_total'))
        if not self.currency_id.is_zero(invoiced - credited):
            return _('يوجد فاتورة مرحّلة لم يصدر لها إشعار دائن كامل. أصدر إشعاراً دائناً كاملاً للفاتورة أولاً ثم أعد المحاولة.')
        if posted.filtered(lambda m: not self.currency_id.is_zero(m.amount_residual)):
            return _('الفاتورة والإشعار الدائن غير مسوّيين بالكامل. سوِّ الفاتورة مع الإشعار الدائن أولاً ثم أعد المحاولة.')
        return False

    def _workshop_return_delivered_stock(self, sale):
        """Create and validate a return for every delivered (done, outgoing) picking of the sale
        order that still has returnable quantities. Raises if a return cannot be validated, so the
        whole action rolls back."""
        self.ensure_one()
        returned = self.env['stock.picking']
        deliveries = sale.picking_ids.filtered(
            lambda p: p.state == 'done' and p.picking_type_code == 'outgoing')
        for picking in deliveries:
            wizard = self.env['stock.return.picking'].with_context(
                active_id=picking.id, active_ids=picking.ids, active_model='stock.picking').create(
                {'picking_id': picking.id})
            if hasattr(wizard, '_onchange_picking_id'):
                wizard._onchange_picking_id()
            lines = wizard.product_return_moves.filtered(lambda l: l.quantity > 0)
            if not lines:
                continue  # already fully returned
            (wizard.product_return_moves - lines).unlink()
            new_picking_id, _picking_type = wizard._create_returns()
            return_picking = self.env['stock.picking'].browse(new_picking_id)
            return_picking.action_assign()
            for move in return_picking.move_ids.filtered(lambda m: m.state not in ('done', 'cancel')):
                move.quantity = move.product_uom_qty
                if 'picked' in move._fields:
                    move.picked = True
            result = return_picking.with_context(
                skip_backorder=True, skip_immediate=True, skip_sms=True, cancel_backorder=True
            ).button_validate()
            if return_picking.state != 'done':
                raise UserError(_('تعذر اعتماد المرتجع المخزني %s تلقائياً (قد يحتاج أرقام تشغيلات/تسلسل). '
                                  'اعتمد المرتجع يدوياً من أمر البيع ثم أعد المحاولة.') % return_picking.name)
            returned |= return_picking
        return returned

    def action_return_to_draft_before_invoice(self):
        """Single «إرجاع للمسودة» button for every case:
        no sale order / sale order without invoice / draft invoices (+ delivered stock) /
        posted invoices fully credited. Payments are never touched."""
        self.check_access_rights('write')
        self.check_access_rule('write')
        if not self.env.user.has_group('yousentech_car_maintain.group_workshop_return_to_draft'):
            raise UserError(_('ليس لديك صلاحية إرجاع أمر العمل للمسودة.'))
        for order in self:
            if order.state not in ('approved', 'in_progress', 'done') or not order.workshop_approved:
                raise UserError(_('إرجاع أمر العمل للمسودة متاح للأوامر المعتمدة فقط.'))
            blocker = order._workshop_return_to_draft_blocker()
            if blocker:
                raise UserError(blocker)
            steps = []  # (label, records) shown as links in the work order history
            sale = order.sale_order_id
            origin = order._get_html_link()
            if sale:
                drafts = order._workshop_current_documents().filtered(lambda m: m.state == 'draft')
                if drafts:
                    drafts.button_cancel()
                    steps.append((_('إلغاء الفواتير/الإشعارات المسودة'), drafts))
                    for move in drafts:
                        move.message_post(body=Markup(_('أُلغيت ضمن «إرجاع للمسودة» لأمر العمل %s.')) % origin)
                returns = order._workshop_return_delivered_stock(sale)
                if returns:
                    steps.append((_('مرتجع مخزني معتمد لقطع الغيار المصروفة'), returns))
                    for picking in returns:
                        picking.message_post(body=Markup(_('مرتجع أُنشئ واعتُمد تلقائياً ضمن «إرجاع للمسودة» لأمر العمل %s.')) % origin)
                if sale.state != 'cancel':
                    if getattr(sale, 'locked', False) and hasattr(sale, 'action_unlock'):
                        sale.action_unlock()
                    sale._action_cancel()
                    steps.append((_('إلغاء أمر البيع ونقله إلى أوامر البيع السابقة'), sale))
                else:
                    steps.append((_('نقل أمر البيع الملغي إلى أوامر البيع السابقة'), sale))
                sale.message_post(body=Markup(_('أُلغي أمر البيع وفُصل عن أمر العمل %s ضمن «إرجاع للمسودة». قد يُنشأ أمر بيع جديد بعد تعديل أمر العمل.')) % origin)
                order.write({'previous_sale_order_ids': [(4, sale.id)], 'sale_order_id': False})
                order.sale_line_ids.write({'sale_line_id': False})
            previous_state = dict(order._fields['state']._description_selection(self.env)).get(order.state, order.state)
            order.write({'state': 'draft', 'workshop_approved': False})
            items = Markup('').join(
                Markup('<li>%s: %s</li>') % (label, Markup('، ').join(rec._get_html_link() for rec in records))
                for label, records in steps)
            body = Markup(_('<p><b>تم إرجاع أمر العمل إلى المسودة للتعديل</b> (من حالة «%s»).</p>')) % previous_state
            if items:
                body += Markup('<p>الخطوات المنفذة:</p><ul>%s</ul>') % items
            else:
                body += Markup(_('<p>لا يوجد أمر بيع مرتبط؛ لم تُنفَّذ أي خطوات مالية أو مخزنية.</p>'))
            body += Markup(_('<p>الدفعات لم تتأثر.</p>'))
            order.message_post(body=body)
        return True

    def action_approve_workshop(self):
        for order in self:
            if order.state != 'draft':
                raise UserError(_('اعتماد أمر العمل متاح في حالة المسودة فقط.'))
            if not order.sale_line_ids:
                raise UserError(_('أضف خدمة أو قطعة غيار قبل الاعتماد.'))
            order._check_zero_price_permissions()
            values = {'workshop_approved': True, 'state': 'approved'}
            if not order.name or order.name == '/':
                # Number from the work order's branch sequence, not the user's active company.
                sequence = self.env['ir.sequence'].with_company(order.company_id).next_by_code('yt.reception.order')
                if not sequence:
                    raise UserError(_('تعذر توليد رقم أمر العمل؛ تحقق من إعدادات التسلسل.'))
                values['name'] = sequence
            order.write(values)
        return True

    workshop_section_nav_enabled = fields.Boolean(
        related='company_id.workshop_section_nav_enabled', readonly=True)

    can_delete_workshop = fields.Boolean(
        string='يمكن حذف أمر العمل', compute='_compute_can_delete_workshop')

    @api.depends('name', 'state', 'workshop_approved', 'sale_order_id',
                 'previous_sale_order_ids', 'advance_payment_ids')
    def _compute_can_delete_workshop(self):
        allowed = self.env.user.has_group(
            'yousentech_car_maintain.group_workshop_delete_draft')
        for order in self:
            order.can_delete_workshop = bool(
                allowed and order.state == 'draft' and not order.workshop_approved
                and (not order.name or order.name == '/')
                and not order.sale_order_id and not order.previous_sale_order_ids
                and not order.advance_payment_ids)

    def _check_workshop_delete_allowed(self):
        if not self.env.user.has_group(
                'yousentech_car_maintain.group_workshop_delete_draft'):
            raise UserError(_('ليس لديك صلاحية حذف أوامر العمل غير المعتمدة.'))
        for order in self:
            if (order.state != 'draft' or order.workshop_approved
                    or (order.name and order.name != '/')):
                raise UserError(_('لا يمكن حذف أمر عمل معتمد أو سبق إصدار رقم تسلسلي له.'))
            if (order.sale_order_id or order.previous_sale_order_ids
                    or order.advance_payment_ids
                    or order._workshop_financial_documents()):
                raise UserError(_('لا يمكن حذف أمر عمل مرتبط بأمر بيع أو دفعات أو مستندات مالية.'))

    def action_delete_unapproved_workshop(self):
        self.ensure_one()
        self.check_access_rights('unlink')
        self.check_access_rule('unlink')
        self._check_workshop_delete_allowed()
        self.unlink()
        # Return to the work-order kanban instead of the generic list view.
        action = self.env.ref(
            'yousentech_car_maintain.action_reception_native').read()[0]
        action['views'] = [
            (self.env.ref('yousentech_car_maintain.view_reception_order_kanban').id, 'kanban'),
            (self.env.ref('yousentech_car_maintain.view_reception_order_tree').id, 'tree'),
            (self.env.ref('yousentech_car_maintain.view_reception_workshop_form').id, 'form'),
        ]
        action['view_mode'] = 'kanban,tree,form'
        action['target'] = 'current'
        action.pop('res_id', None)
        return action

    def unlink(self):
        self._check_workshop_delete_allowed()
        return super().unlink()

    advance_payment_ids = fields.Many2many(
        'account.payment', 'yt_workshop_advance_payment_rel',
        'order_id', 'payment_id', string='دفعات أمر العمل', copy=False, readonly=True)
    payment_count = fields.Integer(compute='_compute_workshop_payment_count')

    @api.depends('advance_payment_ids')
    def _compute_workshop_payment_count(self):
        for order in self:
            order.payment_count = len(order.advance_payment_ids)

    def action_register_workshop_advance(self):
        """Single collection entry point for advances and outstanding invoices."""
        self.ensure_one()
        if self.state == 'cancelled':
            raise UserError(_('لا يمكن تسجيل دفعة لأمر ملغي.'))
        if not self.workshop_approved:
            raise UserError(_('يجب اعتماد أمر العمل قبل تسجيل أي دفعة.'))
        remaining = self._workshop_remaining_to_collect()
        if self.currency_id.is_zero(remaining):
            raise UserError(_('لا يوجد مبلغ متبقٍ للتحصيل لأمر العمل.'))
        return {
            'type': 'ir.actions.act_window',
            'name': _('تسجيل دفعة'),
            'res_model': 'yt.workshop.advance.payment.wizard',
            'view_mode': 'form',
            'target': 'new',
            'context': {'default_order_id': self.id,
                        'allowed_company_ids': [self.company_id.id]},
        }

    @api.depends(
        'amount_total', 'advance_payment_ids',
        'advance_payment_ids.state', 'advance_payment_ids.amount',
        'advance_payment_ids.payment_type', 'advance_payment_ids.currency_id',
        'sale_order_id.invoice_ids', 'sale_order_id.invoice_ids.state',
        'sale_order_id.invoice_ids.amount_residual',
    )
    def _compute_workshop_collection(self):
        for order in self:
            remaining = order._workshop_remaining_to_collect()
            order.workshop_collection_remaining = remaining
            order.workshop_collection_complete = order.currency_id.is_zero(remaining)

    def _workshop_remaining_to_collect(self):
        self.ensure_one()
        self._compute_workshop_amounts()
        documents = self._workshop_financial_documents().filtered(
            lambda move: move.state == 'posted')
        payments = self.advance_payment_ids
        for move in documents:
            payments |= move._get_reconciled_payments()
        payments = payments.filtered(
            lambda payment: payment.state == 'posted'
            and payment.company_id == self.company_id
            and payment.partner_id == self.partner_id)
        received = sum(payment.currency_id._convert(
            payment.amount, self.currency_id, self.company_id, payment.date)
            for payment in payments.filtered(
                lambda payment: payment.payment_type == 'inbound'))
        refunded = sum(payment.currency_id._convert(
            payment.amount, self.currency_id, self.company_id, payment.date)
            for payment in payments.filtered(
                lambda payment: payment.payment_type == 'outbound'))
        ceiling = max(0.0, self.amount_total)
        return max(0.0, ceiling - received + refunded)

    def action_open_workshop_payments(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': _('دفعات أمر العمل'),
            'res_model': 'account.payment',
            'view_mode': 'tree,form',
            'domain': [('id', 'in', self.advance_payment_ids.ids)],
            'context': {'create': False},
        }

    def _reconcile_workshop_advances(self):
        """Match posted customer advances with posted invoice receivables."""
        self.ensure_one()
        invoices = self._workshop_financial_documents().filtered(
            lambda inv: inv.state == 'posted' and inv.move_type == 'out_invoice'
            and inv.amount_residual > 0)
        payments = self.advance_payment_ids.filtered(
            lambda p: p.state == 'posted' and p.payment_type == 'inbound'
            and p.partner_id == self.partner_id and p.company_id == self.company_id)
        for invoice in invoices:
            for payment in payments:
                if invoice.currency_id != payment.currency_id:
                    continue
                invoice_lines = invoice.line_ids.filtered(
                    lambda l: l.account_id.account_type == 'asset_receivable'
                    and not l.reconciled)
                payment_lines = payment.move_id.line_ids.filtered(
                    lambda l: l.account_id.account_type == 'asset_receivable'
                    and not l.reconciled)
                for account in invoice_lines.mapped('account_id'):
                    debit_lines = invoice_lines.filtered(lambda l: l.account_id == account)
                    credit_lines = payment_lines.filtered(lambda l: l.account_id == account)
                    if debit_lines and credit_lines:
                        (debit_lines | credit_lines).reconcile()

    location_id = fields.Many2one(
        'stock.location', string='موقع قطع الغيار',
        domain="[('usage','=','internal'), ('company_id','in',[False,company_id])]",
        check_company=True,
    )
    sale_line_ids = fields.One2many('yt.reception.sale.line', 'order_id', string='الخدمات وقطع الغيار')
    service_line_ids = fields.One2many('yt.reception.sale.line', 'order_id', string='الخدمات',
                                       domain=[('product_id.type', '=', 'service')])
    part_line_ids = fields.One2many('yt.reception.sale.line', 'order_id', string='قطع الغيار',
                                    domain=[('product_id.type', 'in', ['product', 'consu'])])
    sale_order_id = fields.Many2one('sale.order', string='أمر البيع', readonly=True, copy=False)
    previous_sale_order_ids = fields.Many2many(
        'sale.order', 'yt_workshop_previous_sale_rel', 'order_id', 'sale_id',
        string='أوامر البيع السابقة', readonly=True, copy=False)
    can_create_workshop_invoice = fields.Boolean(compute='_compute_can_create_workshop_invoice')

    @api.depends('state', 'workshop_approved', 'partner_id', 'partner_id.pay_type', 'sale_order_id',
                 'sale_order_id.state', 'sale_order_id.invoice_ids',
                 'sale_order_id.invoice_ids.state', 'sale_order_id.invoice_ids.amount_residual',
                 'previous_sale_order_ids')
    def _compute_can_create_workshop_invoice(self):
        for order in self:
            order.can_create_workshop_invoice = order._workshop_can_start_new_billing_cycle()

    invoice_ids = fields.Many2many('account.move', string='الفواتير', compute='_compute_invoices')
    invoice_count = fields.Integer(compute='_compute_invoices')
    refund_ids = fields.Many2many('account.move', string='المرتجعات', compute='_compute_invoices')
    refund_count = fields.Integer(compute='_compute_invoices')
    currency_id = fields.Many2one(related='company_id.currency_id', readonly=True)
    discount_type = fields.Selection([('fixed', 'مبلغ ثابت'), ('percent', 'نسبة مئوية')], default='fixed', string='نوع الخصم')
    discount_value = fields.Float(string='قيمة الخصم', digits='Product Price')
    service_amount = fields.Monetary(compute='_compute_workshop_amounts', currency_field='currency_id')
    parts_amount = fields.Monetary(compute='_compute_workshop_amounts', currency_field='currency_id')
    workshop_collection_remaining = fields.Monetary(
        string='المتبقي للتحصيل', compute='_compute_workshop_collection',
        currency_field='currency_id')
    workshop_collection_complete = fields.Boolean(
        string='اكتمل التحصيل', compute='_compute_workshop_collection')
    amount_before_discount = fields.Monetary(compute='_compute_workshop_amounts', currency_field='currency_id')
    amount_untaxed = fields.Monetary(compute='_compute_workshop_amounts', currency_field='currency_id')
    discount_amount = fields.Monetary(compute='_compute_workshop_amounts', currency_field='currency_id')
    amount_tax = fields.Monetary(compute='_compute_workshop_amounts', currency_field='currency_id')
    amount_total = fields.Monetary(compute='_compute_workshop_amounts', currency_field='currency_id')

    @api.constrains('discount_type', 'discount_value')
    def _check_discount(self):
        for order in self:
            if order.discount_value < 0 or (order.discount_type == 'percent' and order.discount_value > 100):
                raise ValidationError(_('الخصم يجب أن يكون غير سالب، والنسبة لا تتجاوز 100%.'))

    @api.depends(
        'sale_line_ids', 'sale_line_ids.product_uom_qty',
        'sale_line_ids.price_unit', 'sale_line_ids.product_id',
        'service_line_ids', 'service_line_ids.product_uom_qty',
        'service_line_ids.price_unit', 'service_line_ids.product_id',
        'part_line_ids', 'part_line_ids.product_uom_qty',
        'part_line_ids.price_unit', 'part_line_ids.product_id',
        'discount_type', 'discount_value', 'company_id', 'partner_id', 'workshop_tax_id',
    )
    def _compute_workshop_amounts(self):
        for order in self:
            # The editable service/part widgets may contain unsaved NewId lines
            # that are not yet present in the inverse sale_line_ids cache.
            # Compute from the visible collections and keep persisted lines
            # from sale_line_ids only when they are not already represented.
            lines = order.service_line_ids | order.part_line_ids
            lines |= order.sale_line_ids.filtered(lambda line: line not in lines)
            settings = self.env['yt.workshop.finance.settings'].sudo().search(
                [('company_id', '=', order.company_id.id)], limit=1)
            entries = []
            services = parts = gross_excluded = 0.0
            for line in lines:
                if not line.product_id or not line.product_uom_qty:
                    continue
                taxes = order.workshop_tax_id if order.workshop_tax_id else (settings.tax_id if settings.tax_id else line.product_id.taxes_id.filtered(
                    lambda tax: tax.company_id == order.company_id))
                original = taxes.compute_all(
                    line.price_unit, currency=order.currency_id,
                    quantity=line.product_uom_qty, product=line.product_id,
                    partner=order.partner_id) if taxes else {
                        'total_excluded': line.price_unit * line.product_uom_qty,
                        'total_included': line.price_unit * line.product_uom_qty}
                base = original['total_excluded']
                gross_excluded += base
                if line.product_id.type == 'service':
                    services += base
                elif line.product_id.type in ('product', 'consu'):
                    parts += base
                entries.append((line, taxes, base))
            discount = min(gross_excluded, max(0.0,
                gross_excluded * order.discount_value / 100.0
                if order.discount_type == 'percent' else order.discount_value))
            factor = (gross_excluded - discount) / gross_excluded if gross_excluded else 1.0
            tax_total = 0.0
            for line, taxes, base in entries:
                if not taxes:
                    continue
                result = taxes.compute_all(
                    line.price_unit * factor, currency=order.currency_id,
                    quantity=line.product_uom_qty, product=line.product_id,
                    partner=order.partner_id)
                tax_total += result['total_included'] - result['total_excluded']
            order.service_amount = services
            order.parts_amount = parts
            order.amount_before_discount = gross_excluded
            order.amount_untaxed = gross_excluded - discount
            order.discount_amount = discount
            order.amount_tax = tax_total
            order.amount_total = order.amount_untaxed + tax_total

    @api.onchange('service_line_ids', 'part_line_ids', 'sale_line_ids', 'discount_type', 'discount_value')
    def _onchange_workshop_totals(self):
        """Refresh KPI values for unsaved inline One2many changes."""
        self._compute_workshop_amounts()

    @api.depends('sale_order_id.invoice_ids')
    def _compute_invoices(self):
        for order in self:
            documents = order._workshop_financial_documents()
            invoices = documents.filtered(lambda move: move.move_type == 'out_invoice')
            refunds = documents.filtered(lambda move: move.move_type == 'out_refund')
            order.invoice_ids = invoices
            order.invoice_count = len(invoices)
            order.refund_ids = refunds
            order.refund_count = len(refunds)

    @api.constrains('location_id', 'company_id')
    def _check_stock_location_company(self):
        for order in self:
            if order.location_id and order.location_id.company_id and order.location_id.company_id != order.company_id:
                raise ValidationError(_('موقع المخزون يجب أن يتبع شركة أمر العمل.'))

    def _available_at_workshop_location(self, product):
        """Same company/location calculation for displayed stock and validation."""
        self.ensure_one()
        if not product or product.detailed_type != 'product':
            return 0.0
        warehouse = self._get_workshop_warehouse()
        location = self._workshop_source_location(warehouse)
        quants = self.env['stock.quant'].with_company(self.company_id).search([
            ('product_id', '=', product.id),
            ('location_id', '=', location.id),
            ('warehouse_id', '=', warehouse.id),
        ])
        return sum(quants.mapped('quantity')) - sum(quants.mapped('reserved_quantity'))

    @api.model
    def _workshop_default_warehouse(self, company):
        config = self.env['res.user.inventory.config'].search([
            ('user_id', '=', self.env.uid), ('company_id', '=', company.id),
            ('operation_type', '=', 'outgoing')], limit=1)
        warehouse = config.default_warehouse_id or company.default_warehouse_id
        if not warehouse or warehouse.company_id != company:
            raise UserError(_('حدد مستودع المبيعات الافتراضي للمستخدم أو الشركة أولاً.'))
        if config.allowed_warehouse_ids and warehouse not in config.allowed_warehouse_ids:
            raise UserError(_('المستودع الافتراضي غير مسموح للمستخدم.'))
        return warehouse

    def _workshop_source_location(self, warehouse):
        self.ensure_one()
        config = self.env['res.user.inventory.config'].search([
            ('user_id', '=', self.env.uid),
            ('company_id', '=', self.company_id.id),
            ('operation_type', '=', 'outgoing'),
        ], limit=1)
        picking_type = config.picking_type_id if config.picking_type_id and config.picking_type_id.warehouse_id == warehouse and config.picking_type_id.code == 'outgoing' else warehouse.out_type_id
        return picking_type.default_location_src_id or warehouse.lot_stock_id

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            # The branch is the work order's company; never let it fall back to another active company.
            if vals.get('company_id') and not vals.get('branch_id'):
                vals['branch_id'] = vals['company_id']
            if not vals.get('workshop_tax_id'):
                company = self.env['res.company'].browse(vals.get('company_id') or self.env.company.id)
                default_tax = self._workshop_default_sale_tax(company)
                if default_tax:
                    vals['workshop_tax_id'] = default_tax.id
            if not vals.get('location_id'):
                company = self.env['res.company'].browse(vals.get('company_id') or self.env.company.id)
                warehouse = self._workshop_default_warehouse(company)
                config = self.env['res.user.inventory.config'].search([
                    ('user_id', '=', self.env.uid), ('company_id', '=', company.id),
                    ('operation_type', '=', 'outgoing')], limit=1)
                picking_type = config.picking_type_id if config.picking_type_id and config.picking_type_id.warehouse_id == warehouse and config.picking_type_id.code == 'outgoing' else warehouse.out_type_id
                vals['location_id'] = (picking_type.default_location_src_id or warehouse.lot_stock_id).id
        return super().create(vals_list)

    @api.onchange('company_id')
    def _onchange_workshop_company_location(self):
        for order in self:
            if order.company_id:
                warehouse = order._workshop_default_warehouse(order.company_id)
                order.location_id = order._workshop_source_location(warehouse)

    def _check_part_availability(self):
        self.ensure_one()
        warehouse = self._get_workshop_warehouse()
        location = self._workshop_source_location(warehouse)
        if self.location_id and self.location_id != location:
            raise UserError(_('موقع قطع الغيار يجب أن يطابق موقع صرف المستودع المعتمد.'))
        user = self.env.user
        policy = user.has_group('yousentech_inventory_minus_quantity.group_prevent_selling_negative_value')
        exempt = user.override_negative_quantities and user.negative_quantity_type == 'all_orders'
        if not policy or exempt:
            return
        needed = {}
        for line in self.sale_line_ids:
            product = line.product_id
            if product.detailed_type != 'product' or product.categ_id.temp_categ_flag:
                continue
            qty = product.uom_id._compute_quantity(line.product_uom_qty, product.uom_id)
            needed[product] = needed.get(product, 0.0) + qty
        for product, qty in needed.items():
            quants = self.env['stock.quant'].search([
                ('product_id', '=', product.id), ('location_id', '=', location.id),
                ('warehouse_id', '=', warehouse.id)])
            reserved = sum(quants.mapped('reserved_quantity'))
            product.validate_product_quentity(qty, reserved, warehouse.id, location.ids)

    def _workshop_sale_journals(self):
        """Use the configured sales-journal precedence for the current user/company."""
        self.ensure_one()
        company = self.company_id
        if company not in self.env.companies:
            raise UserError(_('ليس لديك صلاحية على شركة أمر العمل.'))
        user = self.env.user
        config = user.journals_ids.filtered(
            lambda row: row.company_id == company and row.journal_type == 'sale')
        configured = config.mapped('allowed_journals').filtered(
            lambda journal: journal.company_id == company and journal.type == 'sale')
        if not configured:
            configured = company.allowed_sale_journals.filtered(
                lambda journal: journal.company_id == company and journal.type == 'sale')
        if not configured:
            configured = self.env['account.journal'].search([
                ('company_id', '=', company.id), ('type', '=', 'sale')])
        return configured

    def _workshop_default_sale_journal(self):
        self.ensure_one()
        allowed = self._workshop_sale_journals()
        if not allowed:
            raise UserError(_('لا توجد يومية مبيعات متاحة لشركة أمر العمل.'))
        config = self.env.user.journals_ids.filtered(
            lambda row: row.company_id == self.company_id and row.journal_type == 'sale')
        user_default = config.mapped('default_journal_id')
        if user_default:
            if len(user_default) != 1 or user_default not in allowed:
                raise UserError(_('يومية المبيعات الافتراضية للمستخدم غير مسموحة في شركة أمر العمل. صحح إعدادات المستخدم.'))
            return user_default
        company_default = self.company_id.sale_journal_id
        if company_default and company_default in allowed:
            return company_default
        if len(allowed) == 1:
            return allowed
        raise UserError(_('توجد عدة يوميات مبيعات مسموحة دون يومية افتراضية صالحة. اضبط الافتراضي للمستخدم أو الشركة أولاً.'))

    def action_create_sale_and_invoice(self):
        self.ensure_one()
        self.check_access_rights('write')
        self.check_access_rule('write')
        if self.state not in ('approved', 'in_progress', 'done') or not self.workshop_approved:
            raise UserError(_('يجب اعتماد أمر العمل قبل إنشاء أمر البيع والفاتورة.'))
        if (self._workshop_invoice_requires_full_payment()
                and not self.currency_id.is_zero(self._workshop_remaining_to_collect())):
            raise UserError(_('إعدادات الورشة تشترط اكتمال تحصيل قيمة أمر العمل قبل إنشاء الفاتورة. سجّل المبلغ المتبقي أولاً.'))
        if not self.sale_line_ids:
            raise UserError(_('أضف الخدمات أو قطع الغيار أولاً.'))
        self._check_zero_price_permissions()
        if not self._workshop_can_start_new_billing_cycle():
            raise UserError(_('لا يمكن إنشاء فاتورة جديدة: أمر البيع المرتبط ما زال نشطاً، أو لم تكتمل تسوية الفواتير والمرتجعات والمدفوعات والمخزون. راجع أمر البيع والمستندات المرتبطة أولاً.'))
        if self.sale_order_id:
            # Only a cancelled SO with fully settled documents may be archived.
            previous = self.sale_order_id
            self.write({'previous_sale_order_ids': [(4, previous.id)],
                        'sale_order_id': False})
            self.sale_line_ids.write({'sale_line_id': False})
        if not self.workshop_approved:
            raise UserError(_('يجب اعتماد أمر العمل قبل إنشاء أمر البيع والفاتورة.'))
        if self.company_id not in self.env.companies:
            raise UserError(_('ليس لديك صلاحية على شركة أمر العمل.'))
        # Validate the user's configured sales journal before creating or confirming a sale order.
        sale_journal = self._workshop_default_sale_journal()
        warehouse = self._get_workshop_warehouse()
        if not self.location_id:
            self.location_id = self._workshop_source_location(warehouse)
        self._check_part_availability()
        # Sale confirmation sources inventory from the warehouse stock location.
        # Do not display stock from a different location as if it were saleable.
        if self.sale_line_ids.filtered(lambda l: l.product_id.type == 'product') and self.location_id != self._workshop_source_location(warehouse):
            raise UserError(_('موقع قطع الغيار (%s) لا يطابق موقع الصرف الأساسي للمستودع (%s). اختر موقع الصرف الصحيح قبل إنشاء أمر البيع، أو اضبط مسار المخزون للمستودع.') % (self.location_id.display_name, self._workshop_source_location(warehouse).display_name))
        lines = []
        self._compute_workshop_amounts()
        settings = self.env['yt.workshop.finance.settings'].sudo().search(
            [('company_id', '=', self.company_id.id)], limit=1)
        gross_excluded = self.amount_untaxed + self.discount_amount
        factor = self.amount_untaxed / gross_excluded if gross_excluded else 1.0
        for line in self.sale_line_ids:
            product = line.product_id.with_company(self.company_id)
            if not product.sale_ok:
                raise UserError(_('الصنف %s غير متاح للبيع.') % product.display_name)
            taxes = self.workshop_tax_id if self.workshop_tax_id else (settings.tax_id if settings.tax_id else product.taxes_id.filtered(lambda t: t.company_id == self.company_id))
            lines.append((0, 0, {
                'product_id': product.id,
                'name': line.name,
                'product_uom_qty': line.product_uom_qty,
                'product_uom': product.uom_id.id,
                'price_unit': line.price_unit * factor,
                'tax_id': [(6, 0, taxes.ids)],
            }))
        so_vals = {
            'partner_id': self.partner_id.id,
            'company_id': self.company_id.id,
            'client_order_ref': self.name,
            'origin': self.name,
            'warehouse_id': warehouse.id,
            'order_line': lines,
        }
        if 'picking_type_id' in self.env['sale.order']._fields:
            config = self.env['res.user.inventory.config'].search([
                ('user_id', '=', self.env.uid), ('company_id', '=', self.company_id.id),
                ('operation_type', '=', 'outgoing')], limit=1)
            picking_type = config.picking_type_id if config.picking_type_id and config.picking_type_id.warehouse_id == warehouse and config.picking_type_id.code == 'outgoing' else warehouse.out_type_id
            so_vals['picking_type_id'] = picking_type.id
        so = self.env['sale.order'].with_company(self.company_id).create(so_vals)
        self.sale_order_id = so.id
        self.sale_line_ids.write({'sale_line_id': False})
        for source, target in zip(self.sale_line_ids, so.order_line.filtered(lambda l: not l.display_type)):
            source.sale_line_id = target.id
        so.action_confirm()
        # A confirmed sale order is the commercial source of truth. Invoice only
        # invoiceable lines: stockable delivered-quantity products require delivery.
        invoiceable = so.order_line.filtered(lambda l: l.qty_to_invoice > 0)
        if len(invoiceable) != len(so.order_line.filtered(lambda l: not l.display_type)):
            raise UserError(_('لا يمكن إصدار الفاتورة تلقائياً: توجد قطع تتطلب إثبات التسليم أولاً حسب سياسة فوترة الصنف. لم يتم إنشاء أمر بيع أو فاتورة.'))
        invoices = so.with_context(default_journal_id=sale_journal.id)._create_invoices()
        if not invoices:
            raise UserError(_('لم تتوفر بنود قابلة للفوترة.'))
        for invoice in invoices:
            if invoice.company_id != self.company_id:
                raise ValidationError(_('شركة الفاتورة لا تطابق شركة أمر العمل.'))
            if invoice.journal_id != sale_journal:
                if invoice.state != 'draft':
                    raise ValidationError(_('لا يمكن تغيير يومية فاتورة مرحلة.'))
                invoice.journal_id = sale_journal.id
        # Store the source workshop order ID on invoices created from this action.
        invoices.write({'workshop_order_ref_id': self.id})
        # Make existing workshop advances visible to the partner cash-invoice
        # posting policy. Its payment wizard uses customer_cash_move_id to link
        # account.payment to the invoice; reuse the posted advances, never
        # create a second payment for the same collection.
        if self.partner_id.pay_type == 'cash':
            if 'customer_cash_move_id' not in self.env['account.payment']._fields:
                raise UserError(_('تعذر ربط دفعات الورشة بالفاتورة: حقل ربط الدفعات في موديول المحاسبة غير متوفر.'))
            advances = self.advance_payment_ids.filtered(
                lambda p: p.state == 'posted' and p.payment_type == 'inbound'
                and p.partner_id == self.partner_id and p.company_id == self.company_id)
            if len(invoices) != 1 and advances:
                raise UserError(_('لا يمكن توزيع دفعات الورشة تلقائيًا على أكثر من فاتورة.'))
            if advances:
                invoice = invoices[:1]
                for payment in advances:
                    existing_invoice = payment.customer_cash_move_id
                    if existing_invoice and existing_invoice != invoice:
                        raise UserError(_('الدفعة %s مرتبطة مسبقًا بفاتورة أخرى؛ لا يمكن ربطها مرتين.') % payment.display_name)
                    if not existing_invoice:
                        payment.write({'customer_cash_move_id': invoice.id})
        # Open the newly created invoice directly; keep the sale order linked
        # for access through the work order's existing sale-order action.
        invoice = invoices[:1]
        return {
            'type': 'ir.actions.act_window',
            'name': _('فاتورة أمر العمل'),
            'res_model': 'account.move',
            'view_mode': 'form',
            'res_id': invoice.id,
            'target': 'current',
        }

    def _get_workshop_warehouse(self):
        self.ensure_one()
        return self._workshop_default_warehouse(self.company_id)

    def action_open_sale_order(self):
        self.ensure_one()
        if not self.sale_order_id:
            raise UserError(_('لم يُنشأ أمر البيع بعد.'))
        return {'type': 'ir.actions.act_window', 'name': _('أمر البيع'),
                'res_model': 'sale.order', 'view_mode': 'form',
                'res_id': self.sale_order_id.id, 'target': 'current'}

    def action_open_workshop_invoices(self):
        self.ensure_one()
        invoices = self._workshop_financial_documents().filtered(
            lambda move: move.move_type == 'out_invoice')
        return {'type': 'ir.actions.act_window', 'name': _('فواتير أمر العمل'),
                'res_model': 'account.move', 'view_mode': 'tree,form',
                'domain': [('id', 'in', invoices.ids)],
                'context': {'create': False}}

    def action_open_workshop_refunds(self):
        self.ensure_one()
        refunds = self._workshop_financial_documents().filtered(
            lambda move: move.move_type == 'out_refund')
        return {'type': 'ir.actions.act_window', 'name': _('مرتجعات أمر العمل'),
                'res_model': 'account.move', 'view_mode': 'tree,form',
                'domain': [('id', 'in', refunds.ids)],
                'context': {'create': False}}

    def action_open_workshop(self):
        self.ensure_one()
        return {'type': 'ir.actions.act_window', 'name': _('أمر العمل'),
                'res_model': 'yt.reception.order', 'view_mode': 'form',
                'views': [(self.env.ref('yousentech_car_maintain.view_reception_workshop_form').id, 'form')],
                'res_id': self.id, 'target': 'current'}


class WorkshopInvoiceReference(models.Model):
    _inherit = 'account.move'

    workshop_order_ref_id = fields.Many2one(
        'yt.reception.order', string='ID مرجع أمر العمل',
        readonly=True, copy=False, index=True, ondelete='set null',
        help='أمر العمل المرتبط بهذه الفاتورة؛ يُعبّأ تلقائياً عند إنشاء الفاتورة من أمر العمل.')

    workshop_order_name = fields.Char(related='workshop_order_ref_id.name', string='رقم أمر العمل', readonly=True)
    workshop_order_partner_id = fields.Many2one(related='workshop_order_ref_id.partner_id', string='العميل', readonly=True)
    workshop_order_vehicle_id = fields.Many2one(related='workshop_order_ref_id.vehicle_id', string='السيارة', readonly=True)
    workshop_vehicle_plate = fields.Char(related='workshop_order_ref_id.vehicle_id.plate_spaced', string='رقم اللوحة', readonly=True)
    workshop_vehicle_make_id = fields.Many2one(related='workshop_order_ref_id.vehicle_id.make_id', string='الشركة المصنعة', readonly=True)
    workshop_vehicle_model_id = fields.Many2one(related='workshop_order_ref_id.vehicle_id.model_id', string='الموديل', readonly=True)
    workshop_vehicle_year = fields.Integer(related='workshop_order_ref_id.vehicle_id.year', string='سنة الصنع', readonly=True)
    workshop_vehicle_vin = fields.Char(related='workshop_order_ref_id.vehicle_id.vin', string='رقم الشاصي', readonly=True)
    workshop_vehicle_color = fields.Char(related='workshop_order_ref_id.vehicle_id.color', string='اللون', readonly=True)
    workshop_order_arrival_at = fields.Datetime(related='workshop_order_ref_id.arrival_at', string='تاريخ الاستقبال', readonly=True)
    workshop_order_odometer_in = fields.Float(related='workshop_order_ref_id.odometer_in', string='عداد الدخول', readonly=True)
    workshop_order_odometer_out = fields.Float(related='workshop_order_ref_id.odometer_out', string='عداد الخروج', readonly=True)
    workshop_order_branch_id = fields.Many2one(related='workshop_order_ref_id.branch_id', string='الفرع', readonly=True)
    workshop_order_advisor_id = fields.Many2one(related='workshop_order_ref_id.advisor_id', string='مستشار الخدمة', readonly=True)
    workshop_order_state = fields.Selection(related='workshop_order_ref_id.state', string='حالة أمر العمل', readonly=True)
    workshop_order_reception_notes = fields.Text(related='workshop_order_ref_id.reception_notes', string='ملاحظات الاستقبال', readonly=True)


class WorkshopCompanyNavigation(models.Model):
    _inherit = 'res.company'

    workshop_section_nav_enabled = fields.Boolean(
        string='تفعيل القائمة الجانبية لأقسام أمر العمل', default=False)


class WorkshopFinanceSettings(models.Model):
    _name = 'yt.workshop.finance.settings'
    _description = 'Workshop financial configuration'
    _rec_name = 'name'

    name = fields.Char(default='الإعدادات المالية للورشة', required=True, readonly=True)
    workshop_section_nav_enabled = fields.Boolean(
        related='company_id.workshop_section_nav_enabled',
        readonly=False, string='تفعيل القائمة الجانبية لأقسام أمر العمل')
    tax_id = fields.Many2one('account.tax', string='ضريبة المبيعات المعتمدة',
                             domain="[('type_tax_use','=','sale')]")
    require_full_payment_before_invoice = fields.Boolean(
        string='لا يتم إنشاء الفاتورة إلا بعد اكتمال الدفع',
        default=True,
        help='عند التفعيل، يجب تحصيل كامل قيمة أمر العمل وتسجيل الدفعات قبل إنشاء أمر البيع والفاتورة.')
    company_id = fields.Many2one('res.company', default=lambda self: self.env.company,
                                 required=True, readonly=True)
    _sql_constraints = [('one_per_company', 'unique(company_id)', 'يوجد سجل إعدادات مالية لهذه الشركة بالفعل.')]

    @api.model
    def action_open_settings(self):
        company = self.env.company
        record = self.search([('company_id', '=', company.id)], limit=1)
        if not record:
            record = self.create({'company_id': company.id})
        return {'type': 'ir.actions.act_window', 'name': _('إعدادات الورشة المالية'),
                'res_model': self._name, 'view_mode': 'form',
                'res_id': record.id, 'target': 'current'}


class WorkshopAdvancePaymentWizard(models.TransientModel):
    _name = 'yt.workshop.advance.payment.wizard'
    _description = 'تسجيل دفعة مقدمة لأمر العمل'

    order_id = fields.Many2one('yt.reception.order', required=True, readonly=True)
    company_id = fields.Many2one('res.company', related='order_id.company_id', readonly=True)
    partner_id = fields.Many2one('res.partner', related='order_id.partner_id', readonly=True)
    allowed_journal_ids = fields.Many2many(
        'account.journal', compute='_compute_allowed_journals')
    journal_id = fields.Many2one('account.journal', string='الصندوق / البنك', required=True,
        domain="[('id', 'in', allowed_journal_ids)]")
    payment_method_line_id = fields.Many2one(
        'account.payment.method.line', string='طريقة الدفع', required=True,
        domain="[('id', 'in', available_payment_method_line_ids)]")
    available_payment_method_line_ids = fields.Many2many(
        'account.payment.method.line', compute='_compute_available_payment_methods')
    amount = fields.Monetary(string='المبلغ', required=True, currency_field='currency_id')
    currency_id = fields.Many2one('res.currency', related='company_id.currency_id', readonly=True)
    payment_date = fields.Date(string='تاريخ الدفعة', default=fields.Date.context_today, required=True)
    memo = fields.Char(string='البيان')

    @api.model
    @api.model
    def default_get(self, fields_list):
        values = super().default_get(fields_list)
        order_id = values.get('order_id') or self.env.context.get('default_order_id')
        if order_id:
            order = self.env['yt.reception.order'].browse(order_id).exists()
            if order:
                if 'journal_id' in fields_list:
                    wizard = self.new({'order_id': order.id})
                    journal = wizard._customer_default_payment_journal()
                    if journal:
                        values['journal_id'] = journal.id
                if 'amount' in fields_list:
                    values['amount'] = order._workshop_remaining_to_collect()
        return values

    def _customer_payment_journals(self):
        self.ensure_one()
        company = self.company_id
        journals = self.env['account.journal']
        if not company:
            return journals
        user_rules = self.env.user.journals_ids.filtered(
            lambda row: row.company_id == company and row.journal_type == 'payment_customer')
        configured = user_rules.mapped('allowed_journals')
        if configured:
            journals = configured
        elif company.allowed_payment_sale_journals:
            journals = company.allowed_payment_sale_journals
        else:
            journals = journals.search([
                ('company_id', '=', company.id),
                ('type', 'in', ('bank', 'cash'))])
        return journals.filtered(
            lambda journal: journal.company_id == company and journal.type in ('bank', 'cash'))

    def _customer_default_payment_journal(self):
        self.ensure_one()
        company = self.company_id
        if not company:
            return self.env['account.journal']
        rules = self.env.user.journals_ids.filtered(
            lambda row: row.company_id == company and row.journal_type == 'payment_customer')
        allowed = self._customer_payment_journals()
        user_default = rules.mapped('default_journal_id')
        if user_default:
            if len(user_default) != 1 or user_default not in allowed:
                raise ValidationError(_('دفتر تحصيل العملاء الافتراضي للمستخدم غير مسموح في شركة أمر العمل.'))
            return user_default
        company_default = company.payment_sale_journal_id
        if company_default:
            if company_default not in allowed:
                raise ValidationError(_('دفتر تحصيل العملاء الافتراضي للشركة غير مسموح.'))
            return company_default
        return allowed[:1] if len(allowed) == 1 else self.env['account.journal']

    @api.depends('company_id')
    def _compute_allowed_journals(self):
        for wizard in self:
            wizard.allowed_journal_ids = wizard._customer_payment_journals()

    @api.onchange('order_id')
    def _onchange_order_journal(self):
        for wizard in self:
            allowed = wizard._customer_payment_journals()
            if wizard.journal_id not in allowed:
                wizard.journal_id = wizard._customer_default_payment_journal()

    @api.depends('journal_id')
    def _compute_available_payment_methods(self):
        for wizard in self:
            wizard.available_payment_method_line_ids = wizard.journal_id.inbound_payment_method_line_ids

    @api.onchange('journal_id')
    def _onchange_journal_id(self):
        for wizard in self:
            available = wizard.journal_id.inbound_payment_method_line_ids
            if wizard.payment_method_line_id not in available:
                wizard.payment_method_line_id = available[:1] if len(available) == 1 else False

    def action_confirm_advance(self):
        self.ensure_one()
        order = self.order_id
        if order.state == 'cancelled':
            raise UserError(_('لا يمكن تسجيل دفعة لأمر ملغي.'))
        if not order.workshop_approved:
            raise UserError(_('يجب اعتماد أمر العمل قبل تسجيل أي دفعة.'))
        if self.amount <= 0:
            raise ValidationError(_('مبلغ الدفعة يجب أن يكون أكبر من صفر.'))
        if self.currency_id.compare_amounts(self.amount, order._workshop_remaining_to_collect()) > 0:
            raise ValidationError(_('مبلغ الدفعة يتجاوز المتبقي من أمر العمل.'))
        if self.journal_id not in self._customer_payment_journals():
            raise ValidationError(_('الصندوق أو البنك غير مسموح به للمستخدم في شركة أمر العمل.'))
        method = self.payment_method_line_id
        if not method or method not in self.journal_id.inbound_payment_method_line_ids:
            raise ValidationError(_('اختر طريقة دفع واردة صالحة للصندوق أو البنك المحدد.'))
        payment = self.env['account.payment'].with_company(order.company_id).create({
            'payment_type': 'inbound',
            'partner_type': 'customer',
            'partner_id': order.partner_id.id,
            'amount': self.amount,
            'date': self.payment_date,
            'journal_id': self.journal_id.id,
            'payment_method_line_id': method.id,
            'ref': self.memo or _('دفعة مقدمة لأمر العمل %s') % order.name,
        })
        payment.action_post()
        order.write({'advance_payment_ids': [(4, payment.id)]})
        order._reconcile_workshop_advances()
        return {'type': 'ir.actions.act_window_close'}

class WorkshopCancelWizard(models.TransientModel):
    _name = 'yt.workshop.cancel.wizard'
    _description = 'Workshop Cancellation Confirmation'

    order_id = fields.Many2one('yt.reception.order', required=True, readonly=True)
    reason = fields.Text(string='سبب الإلغاء', required=True)

    def action_confirm_cancel(self):
        self.ensure_one()
        order = self.order_id
        order.check_access_rights('write')
        order.check_access_rule('write')
        order._check_completed_cancel_permission()
        order._check_finance_before_cancel()
        order.write({'cancel_reason': self.reason, 'state': 'cancelled'})
        order.message_post(body=_('تم إلغاء أمر العمل. السبب: %s') % self.reason)
        return {'type': 'ir.actions.act_window_close'}


class WorkshopInvoiceAdvanceReconciliation(models.Model):
    _inherit = 'account.move'

    def action_post(self):
        result = super().action_post()
        # Reconcile only after the invoice is genuinely posted. The partners
        # module may return a payment wizard instead of posting cash invoices.
        posted = self.filtered(lambda m: m.state == 'posted' and m.move_type == 'out_invoice')
        if posted:
            orders = self.env['yt.reception.order'].search([
                ('sale_order_id.invoice_ids', 'in', posted.ids),
                ('advance_payment_ids', '!=', False),
            ])
            for order in orders:
                order._reconcile_workshop_advances()
        return result
