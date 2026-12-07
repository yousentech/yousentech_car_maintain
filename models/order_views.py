"""Work order list / kanban / pivot support (2026-12-07).

Amounts and vehicle make/model are stored so the list can sum them and the search view,
kanban and pivot can group by them. The computation itself is unchanged
(`_compute_workshop_amounts`); storing only keeps its result in the database.
"""
from odoo import api, fields, models


class WorkshopOrderStoredAmounts(models.Model):
    _inherit = 'yt.reception.order'

    service_amount = fields.Monetary(string='قيمة الخدمات', store=True)
    parts_amount = fields.Monetary(string='قيمة قطع الغيار', store=True)
    amount_before_discount = fields.Monetary(string='الإجمالي قبل الخصم', store=True)
    amount_untaxed = fields.Monetary(string='الإجمالي بعد الخصم', store=True)
    discount_amount = fields.Monetary(string='الخصم', store=True)
    amount_tax = fields.Monetary(string='الضريبة', store=True)
    amount_total = fields.Monetary(string='الإجمالي النهائي', store=True)
    vehicle_make_id = fields.Many2one(string='الشركة المصنعة', store=True)
    vehicle_model_id = fields.Many2one(string='الموديل', store=True)
    vehicle_year = fields.Integer(string='سنة الصنع', store=True)
    vehicle_plate = fields.Char(related='vehicle_id.plate', string='رقم اللوحة')


class WorkshopMaintenanceReportRefs(models.AbstractModel):
    _inherit = 'yt.maintenance.report'

    @api.model
    def get_ui_refs(self):
        """View ids the OWL report needs (work order links must open the workshop form)."""
        return {'order_form_view_id': self.env.ref('yousentech_car_maintain.view_reception_workshop_form').id}
