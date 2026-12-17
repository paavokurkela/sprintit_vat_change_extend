import json
import logging

from odoo import models, _
from odoo.exceptions import UserError
from odoo.tools import float_compare, formatLang

VAT_OLD = 24.0
VAT_NEW = 25.5

_logger = logging.getLogger(__name__)


class AccountTaxChangeWizard(models.TransientModel):
    _inherit = "account.tax.change.wizard"

    def create_all_new_taxes(self):
        vat_change_map = self._get_vat_change_map(raise_if_empty=False)
        tax_map = {}
        tax_group_map = {}

        for company in self.company_ids.sudo():
            _logger.info(f"Creating new {self.tax_new} taxes for company {company.name}")

            if str(company.id) in vat_change_map:
                raise UserError(_("New taxes have already been created for company %s.") % company.name)
            else:
                vat_change_map[company.id] = {}

            self = self.sudo().with_company(company).with_context(lang=self.default_lang.code)
            taxes_to_update = self.get_taxes_to_update(company)
            tax_groups_to_update = taxes_to_update.mapped("tax_group_id")

            # Create new tax groups.
            for old_tax_group in tax_groups_to_update:
                new_tax_group = old_tax_group.with_context(lang=self.default_lang.code).copy()
                tax_group_map[old_tax_group.id] = new_tax_group

                # Generate new names.
                for lang in self.replace_langs:
                    old_tax_group = old_tax_group.with_context(lang=lang.code)
                    new_tax_group = new_tax_group.with_context(lang=lang.code)
                    new_tax_group.name = self.format_new_tax_name(
                        env=new_tax_group.env, old_name=old_tax_group.name, remove_copy_text=True)

                _logger.info(f"Created new tax group {new_tax_group.name} from {old_tax_group.name}")

            # Create new taxes.
            for old_tax in taxes_to_update:
                new_tax = old_tax.with_context(lang=self.default_lang.code).copy()
                tax_map[old_tax.id] = new_tax

                # Generate new names, descriptions and invoice labels.
                for lang in self.replace_langs:
                    old_tax = old_tax.with_context(lang=lang.code)
                    new_tax = new_tax.with_context(lang=lang.code)
                    new_tax.name = self.format_new_tax_name(env=new_tax.env, old_name=old_tax.name, remove_copy_text=True)

                    if new_tax.description:
                        new_tax.description = self.format_new_tax_name(env=new_tax.env, old_name=old_tax.description)

                new_tax = new_tax.with_context(lang=self.default_lang.code)
                new_tax.amount = VAT_NEW
                new_tax.tax_group_id = tax_group_map[old_tax.tax_group_id.id].id
                vat_change_map[company.id][old_tax.id] = new_tax.id
                _logger.info(f"Created new tax {new_tax.name} from {old_tax.name}")

            # Create new tax mappings in fiscal positions.
            tax_mappings_to_update = self.env["account.fiscal.position.tax"].search([
                ("tax_src_id", "in", taxes_to_update.ids),
                ("tax_dest_active", "=", True),
                ("company_id", "=", company.id),
            ])

            for old_tax_mapping in tax_mappings_to_update:
                new_tax_src = tax_map[old_tax_mapping.tax_src_id.id]
                new_tax_dest = tax_map.get(old_tax_mapping.tax_dest_id.id, old_tax_mapping.tax_dest_id)

                self.env["account.fiscal.position.tax"].create({
                    "position_id": old_tax_mapping.position_id.id,
                    "tax_src_id": new_tax_src.id,
                    "tax_dest_id": new_tax_dest.id,
                    "company_id": company.id,
                })

                _logger.info(
                    f"Created new tax mapping from {new_tax_src.name} -> {new_tax_dest.name} from "
                    f"{old_tax_mapping.tax_src_id.name} -> {old_tax_mapping.tax_dest_id.name} in fiscal position "
                    f"{old_tax_mapping.position_id.name}"
                )

            company.message_post(body=_("New %(rate)s%% taxes created by %(user)s.") % {"rate": self.fmt_tax(self.tax_new), "user": self.env.user.name})

        # Store tax IDs as a system parameter for use in step two.
        self.env["ir.config_parameter"].sudo().set_param("account.vat_change_map", json.dumps(vat_change_map))

    def format_new_tax_name(self, env, old_name, remove_copy_text=False):
        formatted_percentage = formatLang(env=env, value=VAT_NEW, digits=1)

        if "24" not in old_name:
            new_name = f"{old_name} ({formatted_percentage}%)"
        else:
            new_name = old_name.replace("24.0", "25.5").replace("24,0", "25,5").replace("24", formatted_percentage)

        if remove_copy_text:
            new_name = new_name.replace(" (Copy)", "")

        return new_name

    def get_taxes_to_update(self, company):
        taxes = self.env["account.tax"].search([
            ("tax_group_id.country_code", "=", "FI"),
            ("company_id", "=", company.id),
            ("active", "=", True),
            ("amount_type", "!=", "group"),
        ])

        return taxes.filtered(lambda tax: float_compare(tax.amount, VAT_OLD, precision_digits=2) == 0)

    def update_default_taxes(self):
        vat_change_map = self._get_vat_change_map(raise_if_empty=True)

        for company in self.company_ids.sudo():
            self = self.sudo().with_company(company)
            company_vat_change_map = vat_change_map.get(str(company.id), {})
            new_sale_tax_id = company_vat_change_map.get(str(company.account_sale_tax_id.id))
            new_purchase_tax_id = company_vat_change_map.get(str(company.account_purchase_tax_id.id))

            if new_sale_tax_id:
                company.account_sale_tax_id = new_sale_tax_id

            if new_purchase_tax_id:
                company.account_purchase_tax_id = new_purchase_tax_id

            company.message_post(body=_("Default taxes updated by %s.") % self.env.user.name)

    def update_product_taxes(self):
        vat_change_map = self._get_vat_change_map(raise_if_empty=True)

        for company in self.company_ids.sudo():
            self = self.sudo().with_company(company)
            company_vat_change_map = vat_change_map.get(str(company.id), {})

            for product in self.env["product.template"].search(["|", ("company_id", "=", company.id), ("company_id", "=", False)]):
                # Customer taxes
                for old_tax in product.taxes_id:
                    new_tax_id = company_vat_change_map.get(str(old_tax.id))

                    if new_tax_id:
                        product.taxes_id = [(3, old_tax.id), (4, new_tax_id)]

                # Vendor taxes
                for old_tax in product.supplier_taxes_id:
                    new_tax_id = company_vat_change_map.get(str(old_tax.id))

                    if new_tax_id:
                        product.supplier_taxes_id = [(3, old_tax.id), (4, new_tax_id)]

            company.message_post(body=_("Product taxes updated by %s.") % self.env.user.name)

    def action_update_product_taxes(self):
        self.update_product_taxes()

        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": "Success!",
                "message": _("Product taxes updated."),
                "type": "success",
                "sticky": True,
            }
        }

    def _get_vat_change_map(self, raise_if_empty):
        vat_change_map = self.env["ir.config_parameter"].sudo().get_param("account.vat_change_map", default="{}")
        vat_change_map = json.loads(vat_change_map)

        if not vat_change_map and raise_if_empty:
            raise UserError(_("No VAT change data found. Did you create the new taxes?"))

        return vat_change_map
