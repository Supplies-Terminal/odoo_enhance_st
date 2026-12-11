# -*- coding: UTF-8 -*-
# Part of Softhealer Technologies.

from odoo import models, fields, api, _
from odoo.exceptions import AccessError, UserError, ValidationError
from psycopg2 import OperationalError
from pytz import timezone
from datetime import datetime, time
import pytz

import logging
import json
_logger = logging.getLogger(__name__)


class AccountInvoice(models.Model):
    _inherit = 'account.move'

    def _check_invoice_no_payment_group(self):
        if not self.env.su and self.env.user.has_group("odoo_enhance_st.group_invoice_no_payment"):
            raise AccessError(_("You are not allowed to operate payments."))

    def action_register_payment(self):
        self._check_invoice_no_payment_group()
        return super().action_register_payment()

    def js_assign_outstanding_line(self, line_id):
        self._check_invoice_no_payment_group()
        return super().js_assign_outstanding_line(line_id)

    def js_remove_outstanding_partial(self, partial_id):
        self._check_invoice_no_payment_group()
        return super().js_remove_outstanding_partial(partial_id)

    # 类级别的防重复锁
    _billing_update_locks = {}

    operating_company_id = fields.Many2one('res.company', index=True, string='Operating Company', required=False, domain=[('is_virtual', '=', True)])
    is_sales_company = fields.Boolean(string='Current Company is Virtual', compute='_compute_is_sales_company')
    @api.depends('company_id')
    def _compute_is_sales_company(self):
        for order in self:
            if order.company_id:
                order.is_sales_company = order.company_id.private_product_only == False and order.company_id.private_contact_only == False
            else:
                order.is_sales_company = False

    @api.model
    def create(self, vals):
        move = super(AccountInvoice, self).create(vals)
        if move.state == 'posted' and not self.env.context.get('defer_daily_settlement'):
            move._update_daily_settlement()
        return move

    def write(self, vals):
        # 记录修改前的invoice_date，用于后续处理
        old_invoice_dates = {}
        if 'invoice_date' in vals and not self.env.context.get('skip_invoice_date_update'):
            for record in self:
                old_invoice_dates[record.id] = record.invoice_date
        
        settlement_fields = {'state', 'invoice_date', 'date', 'operating_company_id', 'invoice_line_ids',
                             'line_ids', 'move_type', 'partner_id', 'company_id', 'currency_id'}
        update_settlement = not self.env.context.get('defer_daily_settlement') and bool(settlement_fields & vals.keys())
        old_scopes = {
            (operator.id, move.company_id.id, move.invoice_date)
            for move in self.filtered(lambda m: m.state == 'posted' and m.invoice_date)
            for operator in [move._daily_settlement_operator()] if operator and operator != move.company_id
        } if update_settlement else set()
        res = super(AccountInvoice, self).write(vals)
        if old_scopes:
            companies = self.env['res.company']
            new_scopes = {(m._daily_settlement_operator().id, m.company_id.id, m.invoice_date)
                          for m in self if m.state == 'posted' and m.invoice_date}
            for operator, seller, day in sorted(old_scopes - new_scopes, key=lambda q: (q[1], q[0], q[2])):
                self._daily_settlement_scope(companies.browse(operator), companies.browse(seller), day)
        if update_settlement:
            self._update_daily_settlement()
        for record in self:
            
            # 只处理两个关键事件：reset to draft 和 confirm invoice
            if 'state' in vals:
                try:
                    if vals['state'] in ['draft', 'posted']:
                        # 统一处理发票状态变化
                        record._handle_invoice_state_change()
                except OperationalError:
                    raise
                except Exception as e:
                    _logger.error(f"处理发票 {record.id} 状态变化时出错: {str(e)}")
                    # 如果是不平衡账单错误或其他关键错误，应该阻止发票状态变化
                    if "unbalanced journal entry" in str(e) or "Cannot create" in str(e):
                        _logger.error(f"关键错误，阻止发票状态变化")
                        raise
                    else:
                        # 其他非关键错误只记录，不阻止发票状态变化
                        _logger.error(f"非关键错误，发票状态变化将继续，但账单更新可能失败")
            
            # 处理invoice_date修改的情况（只在非跳过上下文中执行）
            if 'invoice_date' in vals and record.id in old_invoice_dates and not self.env.context.get('skip_invoice_date_update'):
                old_date = old_invoice_dates[record.id]
                new_date = vals['invoice_date']
                
                # 如果发票日期确实发生了变化，且发票已过账
                if old_date != new_date and record.state == 'posted':
                    _logger.info(f"发票 {record.id} 的日期从 {old_date} 修改为 {new_date}，需要重新更新账单")
                    try:
                        # 首先处理旧日期的账单更新（移除该发票的影响）
                        if old_date:
                            _logger.info(f"处理旧日期 {old_date} 的账单更新")
                            record._handle_invoice_state_change(target_date=old_date)
                        
                        # 然后处理新日期的账单更新（添加该发票的影响）
                        _logger.info(f"处理新日期 {new_date} 的账单更新")
                        record._handle_invoice_state_change(target_date=new_date)
                        
                        _logger.info(f"发票 {record.id} 日期修改后的账单更新完成")
                    except OperationalError:
                        raise
                    except Exception as e:
                        _logger.error(f"处理发票 {record.id} 日期修改后的账单更新时出错: {str(e)}")
        return res

    def _create_adjustment_bill(self, billing_company, mapping, invoice_date, adjustment_amount, total_amount_tax_bill, total_amount_notax_bill):
        """创建调整账单"""
        _logger.info(f"Creating adjustment bill for company {billing_company.id}, date {invoice_date}, amount {adjustment_amount}")
        
        # 获取产品和账户信息
        product_with_tax, expense_account_tax, supplier_taxes = self._get_product_and_accounts(
            billing_company, 'Daily Settlement Products with TAX', 'expense'
        )
        product_without_tax, expense_account_notax, _ = self._get_product_and_accounts(
            billing_company, 'Daily Settlement Products without TAX', 'expense'
        )
        
        # 获取采购日记账
        sales_journal = self.env['account.journal'].sudo().search([
            ('type', '=', 'purchase'),
            ('company_id', '=', billing_company.id)
        ], limit=1)
        
        # 使用映射中的billing_partner_id作为供应商
        vendor_partner_id = mapping.billing_partner_id.id
        billing_account_id = self._get_mapping_billing_account(mapping, billing_company).id
        
        # 准备调整账单行
        invoice_line_ids = []
        
        # 根据调整金额的正负决定是借方还是贷方
        if adjustment_amount > 0:
            # 需要增加金额：创建借方行
            if total_amount_tax_bill > 0:
                invoice_line_ids.append((0, 0, {
                    'product_id': product_with_tax.id,
                    'quantity': 1.0,
                    'price_unit': total_amount_tax_bill / (1 + sum(tax.amount/100.0 for tax in supplier_taxes)) if supplier_taxes else total_amount_tax_bill,
                    'name': f"Adjustment - {product_with_tax.name}",
                    'account_id': billing_account_id,
                    'tax_ids': [(6, 0, supplier_taxes.ids)] if supplier_taxes else []
                }))
            
            if total_amount_notax_bill > 0:
                invoice_line_ids.append((0, 0, {
                    'product_id': product_without_tax.id,
                    'quantity': 1.0,
                    'price_unit': total_amount_notax_bill,
                    'name': f"Adjustment - {product_without_tax.name}",
                    'account_id': billing_account_id,
                    'tax_ids': []
                }))
        else:
            # 需要减少金额：创建贷方行（负数）
            adjustment_amount = abs(adjustment_amount)
            if total_amount_tax_bill > 0:
                invoice_line_ids.append((0, 0, {
                    'product_id': product_with_tax.id,
                    'quantity': -1.0,  # 负数数量
                    'price_unit': total_amount_tax_bill / (1 + sum(tax.amount/100.0 for tax in supplier_taxes)) if supplier_taxes else total_amount_tax_bill,
                    'name': f"Adjustment - {product_with_tax.name}",
                    'account_id': billing_account_id,
                    'tax_ids': [(6, 0, supplier_taxes.ids)] if supplier_taxes else []
                }))
            
            if total_amount_notax_bill > 0:
                invoice_line_ids.append((0, 0, {
                    'product_id': product_without_tax.id,
                    'quantity': -1.0,  # 负数数量
                    'name': f"Adjustment - {product_without_tax.name}",
                    'price_unit': total_amount_notax_bill,
                    'account_id': billing_account_id,
                    'tax_ids': []
                }))
        
        # 创建调整账单
        adjustment_bill_vals = {
            'move_type': 'in_invoice',
            'partner_id': vendor_partner_id,
            'company_id': billing_company.id,
            'journal_id': sales_journal.id,
            'invoice_date': invoice_date,
            'invoice_line_ids': invoice_line_ids,
            'invoice_origin': 'Auto Billing',
            'ref': f'Adjustment for {invoice_date}',
        }
        
        adjustment_bill = self.env['account.move'].sudo().create(adjustment_bill_vals)
        _logger.info(f"Created adjustment bill: {adjustment_bill.id}")
        
        return adjustment_bill

    def unlink(self):
        return super(AccountInvoice, self).unlink()

    def _get_product_and_accounts(self, company, product_name, account_type):
        """
        获取商品及其科目和税务。
        """
        product = self.env['product.product'].with_company(company.id).search([
            ('name', '=', product_name)
        ], limit=1)
        if not product:
            raise UserError(f"Product '{product_name}' is not available for company {company.name}.")
        
        if account_type == 'income':
            account = product.property_account_income_id or \
                      product.categ_id.with_company(company.id).property_account_income_categ_id
            taxes = product.taxes_id.filtered(lambda tax: tax.company_id == company)
        elif account_type == 'expense':
            account = product.property_account_expense_id or \
                      product.categ_id.with_company(company.id).property_account_expense_categ_id
            taxes = product.supplier_taxes_id.filtered(lambda tax: tax.company_id == company)
        else:
            raise ValueError("Invalid account_type. Use 'income' or 'expense'.")
        
        return product, account, taxes

    def _get_settlement_move(self, company, move_type, partner_id, origin, date):
        """
        查询结算发票或账单（所有状态）。
        返回所有匹配的记录，包括draft和posted状态。
        """
        return self.env['account.move'].sudo().search([
            ('company_id', '=', company.id),
            ('move_type', '=', move_type),
            ('invoice_date', '=', date),
            ('partner_id', '=', partner_id),
            ('invoice_origin', '=', origin),
            ('state', 'in', ['draft', 'posted']),
        ])

    def _daily_settlement_operator(self):
        self.ensure_one()
        if self.move_type == 'out_invoice':
            return self.operating_company_id
        if self.move_type == 'out_refund':
            return self.operating_company_id or self.reversed_entry_id.operating_company_id
        return self.env['res.company']

    def _daily_settlement_sources(self, operator, seller, day):
        return self.sudo().search([
            ('company_id', '=', seller.id), ('invoice_date', '=', day),
            ('state', '=', 'posted'),
            '|', '&', ('move_type', '=', 'out_invoice'), ('operating_company_id', '=', operator.id),
            '&', ('move_type', '=', 'out_refund'),
            '|', ('operating_company_id', '=', operator.id),
            '&', ('operating_company_id', '=', False), ('reversed_entry_id.operating_company_id', '=', operator.id),
        ])

    def _daily_settlement_totals(self):
        """Return signed taxable gross, exempt gross and posted tax."""
        taxable = exempt = tax = 0.0
        for move in self:
            sign = -1 if move.move_type in ('out_refund', 'in_refund') else 1
            exempt_gross = sum(
                line.price_total for line in move.invoice_line_ids
                if not line.display_type and not line.tax_ids.flatten_taxes_hierarchy().filtered('amount')
            )
            exempt += sign * exempt_gross
            taxable += sign * (move.amount_total - exempt_gross)
            tax += sign * move.amount_tax
        return taxable, exempt, tax

    def _daily_settlement_scope(self, operator, seller, day):
        # A write gives Repeatable Read an actual version conflict. An advisory
        # lock alone cannot refresh a transaction that started before its peer.
        self.env.cr.execute('UPDATE res_company SET write_date=write_date WHERE id=%s', [seller.id])
        sources = self._daily_settlement_sources(operator, seller, day)
        legs = []
        for company, other, directions in (
            (operator, seller, ('out_invoice', 'out_refund')),
            (seller, operator, ('in_invoice', 'in_refund')),
        ):
            docs = self.sudo().with_company(company).search([
                ('company_id', '=', company.id), ('partner_id', '=', other.partner_id.id),
                ('invoice_date', '=', day), ('move_type', 'in', directions),
                ('invoice_origin', 'in', ('Daily Settlement', 'Daily Settlement Adjustment')),
                ('state', 'in', ('draft', 'posted', 'cancel')),
            ])
            legs.append(docs)
        activation = fields.Datetime.to_datetime(self.env['ir.config_parameter'].sudo().get_param(
            'odoo_enhance_st.daily_settlement_hotfix_from'
        ))
        # The confirmed incident stays under review regardless of deployment configuration.
        protected = (operator.id, seller.id, fields.Date.to_string(day)) == (9, 2, '2025-08-08')
        protected |= bool(activation and any(
            m.invoice_origin == 'Daily Settlement Adjustment' and m.create_date < activation
            for leg in legs for m in leg
        ))

        currency = operator.currency_id
        booked = []
        has_reversal = False
        invalid_legs = False
        has_active_legs = False
        for leg in legs:
            effective = leg.filtered(lambda m: m.state != 'cancel')
            children = leg.reversal_move_id.filtered(lambda m: m.state == 'posted')
            while children - effective:
                effective |= children
                children = children.reversal_move_id.filtered(lambda m: m.state == 'posted')
            invalid_legs |= any(
                m.state != 'posted' or m.date != day or m.invoice_date != day
                or m.currency_id != currency or m.company_id != leg.company_id
                or m.partner_id != leg.partner_id for m in effective
            )
            has_active_legs |= bool(effective)
            has_reversal |= bool(effective.reversed_entry_id)
            booked.append(effective.filtered(lambda m: m.state == 'posted')._daily_settlement_totals())

        expected = sources._daily_settlement_totals()
        deltas = [tuple(currency.round(a-b) for a, b in zip(expected, leg)) for leg in booked]
        if protected:
            if invalid_legs or any(any(delta) for delta in deltas):
                def breakdown(amounts):
                    gross = sum(amounts[:2])
                    return tuple(round(currency.round(value), currency.decimal_places)
                                 for value in (gross - amounts[2], amounts[2], gross))

                _logger.warning(
                    'DAILY_SETTLEMENT_HISTORICAL_REVIEW operator=%s seller=%s day=%s currency=%s '
                    'amount_order=untaxed,tax,gross expected=%s booked=%s difference=%s',
                    operator.id, seller.id, day, currency.name, breakdown(expected),
                    [breakdown(leg) for leg in booked], [breakdown(delta) for delta in deltas],
                )
            return

        if currency != seller.currency_id or any(m.currency_id != currency for m in sources):
            raise UserError(_('Daily Settlement currency requires finance review.'))
        if invalid_legs:
            raise UserError(_('Daily Settlement has a draft, reversal, currency or accounting date requiring review.'))
        if deltas[0] != deltas[1]:
            raise UserError(_('Daily Settlement legs differ. Accounting review is required.'))

        delta = deltas[0]
        # Leave a residual tax cent on the existing settlement when the taxable base
        # has no increment or the taxable gross itself has no increment.
        taxable_gross, exempt_gross, tax = delta
        if (has_active_legs and not has_reversal and 0 < abs(tax) <= currency.rounding
                and (not taxable_gross or currency.is_zero(taxable_gross - tax))):
            _logger.info(
                'DAILY_SETTLEMENT_TAX_ROUNDING operator=%s seller=%s day=%s currency=%s '
                'tax_difference=%s taxable_gross_difference=%s',
                operator.id, seller.id, day, currency.name, tax, taxable_gross,
            )
            delta = (0.0, exempt_gross, 0.0)
        if not any(delta):
            return
        if has_reversal:
            raise UserError(_('Daily Settlement already has an explicit reversal. Finance must review the remaining difference.'))

        # The invoice date defines the settlement scope even when a source posted in another month.
        cross_period_sources = sources.filtered(lambda m: m.date.replace(day=1) != day.replace(day=1))
        if cross_period_sources:
            _logger.info(
                'DAILY_SETTLEMENT_SOURCE_GL_PERIOD operator=%s seller=%s day=%s sources=%s',
                operator.id, seller.id, day, [(m.id, m.date) for m in cross_period_sources],
            )

        model = self.sudo().with_context(allowed_company_ids=[operator.id, seller.id])
        with self.env.cr.savepoint():
            if not has_active_legs and sum(delta[:2]) >= 0:
                pair = (
                    model._create_settlement_invoice(operator, seller, day, *delta[:2], expected_tax=delta[2]),
                    model._create_settlement_bill(seller, operator, day, *delta[:2], expected_tax=delta[2]),
                )
            else:
                pair = (
                    model._create_settlement_adjustment_invoice(operator, seller, day, *delta[:2]),
                    model._create_settlement_adjustment_bill(seller, operator, day, *delta[:2]),
                )
            for leg in pair:
                actual = leg._daily_settlement_totals() if leg else None
                if (leg and leg.state == 'posted' and leg.date == day and leg.invoice_date == day
                        and all(currency.is_zero(a-b) for a, b in zip(actual, delta))):
                    continue
                _logger.warning(
                    'DAILY_SETTLEMENT_POST_MISMATCH operator=%s seller=%s settlement_day=%s '
                    'move_id=%s company=%s state=%s invoice_date=%s accounting_date=%s currency=%s '
                    'amount_order=taxable_gross,exempt_gross,tax a=%s b=%s',
                    operator.id, seller.id, day,
                    leg.id if leg else None, leg.company_id.id if leg else None,
                    leg.state if leg else None, leg.invoice_date if leg else None,
                    leg.date if leg else None, currency.name,
                    actual, delta,
                )
                raise UserError(_('Daily Settlement source amounts, tax or accounting date did not match.'))

    def _update_daily_settlement(self):
        scopes = {
            (operator.id, move.company_id.id, move.invoice_date)
            for move in self.filtered(lambda m: m.state == 'posted' and m.invoice_date)
            for operator in [move._daily_settlement_operator()] if operator and operator != move.company_id
        }
        companies = self.env['res.company']
        for operator_id, seller_id, day in sorted(scopes, key=lambda scope: (scope[1], scope[0], scope[2])):
            self._daily_settlement_scope(companies.browse(operator_id), companies.browse(seller_id), day)

    def _post(self, soft=True):
        if self.env.context.get('defer_daily_settlement'):
            return super()._post(soft=soft)
        posted = super(AccountInvoice, self.with_context(defer_daily_settlement=True))._post(soft=soft)
        posted.with_env(self.env)._update_daily_settlement()
        return posted.with_env(self.env)

    def _apply_daily_settlement_tax_rounding(self, taxable_gross, expected_tax):
        self.ensure_one()
        if expected_tax is None:
            return
        currency = self.currency_id
        tax_difference = currency.round(expected_tax - self.amount_tax)
        if abs(tax_difference) > currency.rounding:
            return
        taxable_line = self.invoice_line_ids.filtered('tax_ids')
        if len(taxable_line) != 1 or len(taxable_line.tax_ids) != 1:
            return
        tax = taxable_line.tax_ids
        if tax.amount_type != 'percent' or tax.price_include:
            return
        gross_difference = currency.round(taxable_gross - taxable_line.price_total)
        if abs(gross_difference) > currency.rounding or not (tax_difference or gross_difference):
            return

        # Preserve source net and gross when aggregating individually rounded customer taxes.
        self.write({'invoice_line_ids': [(1, taxable_line.id, {'price_unit': taxable_gross - expected_tax})]})
        totals = json.loads(self.tax_totals_json)
        groups = [group for subtotal in totals['groups_by_subtotal'].values() for group in subtotal]
        if len(groups) == 1:
            groups[0]['tax_group_amount'] = expected_tax
            draft = self.with_context(check_move_validity=False)
            draft.tax_totals_json = json.dumps(totals)
            draft._onchange_tax_totals_json()

    def _create_settlement_invoice(self, operating_company, sales_company, settlement_date, amount_tax, amount_notax,
                                   expected_tax=None):
        """创建新的结算发票"""
        product_with_tax, income_account_tax, taxes = self._get_product_and_accounts(
            operating_company, 'Daily Settlement Products with TAX', 'income'
        )
        product_without_tax, income_account_notax, _ = self._get_product_and_accounts(
            operating_company, 'Daily Settlement Products without TAX', 'income'
        )
        operating_journal = self.env['account.journal'].sudo().search([
            ('type', '=', 'sale'),
            ('company_id', '=', operating_company.id)
        ], limit=1)
        
        invoice_line_ids = []
        # 只有当含税金额大于0时才添加含税行
        if not operating_company.currency_id.is_zero(amount_tax):
            invoice_line_ids.append((0, 0, {
                'product_id': product_with_tax.id,
                'quantity': 1.0,
                'price_unit': amount_tax / (1 + sum(tax.amount/100.0 for tax in taxes)) if taxes else amount_tax,
                'name': product_with_tax.name,
                'account_id': income_account_tax.id,
                'tax_ids': [(6, 0, taxes.ids)] if taxes else []
            }))
        
        # 只有当不含税金额大于0时才添加不含税行
        if not operating_company.currency_id.is_zero(amount_notax):
            invoice_line_ids.append((0, 0, {
                'product_id': product_without_tax.id,
                'quantity': 1.0,
                'price_unit': amount_notax,
                'name': product_without_tax.name,
                'account_id': income_account_notax.id,
                'tax_ids': []
            }))
        
        if invoice_line_ids:
            invoice_vals = {
                'move_type': 'out_invoice',
                'partner_id': sales_company.partner_id.id,
                'company_id': operating_company.id,
                'journal_id': operating_journal.id,
                'invoice_date': settlement_date,
                'invoice_origin': 'Daily Settlement',
                'invoice_line_ids': invoice_line_ids
            }
            settlement_invoice = self.env['account.move'].with_company(operating_company.id).create(invoice_vals)
            settlement_invoice._apply_daily_settlement_tax_rounding(amount_tax, expected_tax)
            settlement_invoice.action_post()
            _logger.info(f"Created new settlement Invoice: {settlement_invoice.id}")
            return settlement_invoice
        return None
    
    def _create_settlement_bill(self, sales_company, operating_company, settlement_date, amount_tax, amount_notax,
                                expected_tax=None):
        """创建新的结算账单"""
        product_with_tax_sales, expense_account_tax, supplier_taxes = self._get_product_and_accounts(
            sales_company, 'Daily Settlement Products with TAX', 'expense'
        )
        product_without_tax_sales, expense_account_notax, _ = self._get_product_and_accounts(
            sales_company, 'Daily Settlement Products without TAX', 'expense'
        )
        sales_journal = self.env['account.journal'].sudo().search([
            ('type', '=', 'purchase'),
            ('company_id', '=', sales_company.id)
        ], limit=1)
        
        invoice_line_ids = []
        # 只有当含税金额大于0时才添加含税行
        if not operating_company.currency_id.is_zero(amount_tax):
            invoice_line_ids.append((0, 0, {
                'product_id': product_with_tax_sales.id,
                'quantity': 1.0,
                'price_unit': amount_tax / (1 + sum(tax.amount/100.0 for tax in supplier_taxes)) if supplier_taxes else amount_tax,
                'name': product_with_tax_sales.name,
                'account_id': expense_account_tax.id,
                'tax_ids': [(6, 0, supplier_taxes.ids)] if supplier_taxes else []
            }))
        
        # 只有当不含税金额大于0时才添加不含税行
        if not operating_company.currency_id.is_zero(amount_notax):
            invoice_line_ids.append((0, 0, {
                'product_id': product_without_tax_sales.id,
                'quantity': 1.0,
                'price_unit': amount_notax,
                'name': product_without_tax_sales.name,
                'account_id': expense_account_notax.id,
                'tax_ids': []
            }))
        
        if invoice_line_ids:
            bill_vals = {
                'move_type': 'in_invoice',
                'partner_id': operating_company.partner_id.id,
                'company_id': sales_company.id,
                'journal_id': sales_journal.id,
                'invoice_date': settlement_date,
                'invoice_origin': 'Daily Settlement',
                'invoice_line_ids': invoice_line_ids
            }
            settlement_bill = self.env['account.move'].with_company(sales_company.id).create(bill_vals)
            settlement_bill._apply_daily_settlement_tax_rounding(amount_tax, expected_tax)
            settlement_bill.action_post()
            _logger.info(f"Created new settlement Bill: {settlement_bill.id}")
            return settlement_bill
        return None
    
    def _create_settlement_adjustment_invoice(self, operating_company, sales_company, settlement_date, diff_amount_tax, diff_amount_notax):
        """创建结算发票的adjustment（当存在已paid的结算发票时）"""
        product_with_tax, income_account_tax, taxes = self._get_product_and_accounts(
            operating_company, 'Daily Settlement Products with TAX', 'income'
        )
        product_without_tax, income_account_notax, _ = self._get_product_and_accounts(
            operating_company, 'Daily Settlement Products without TAX', 'income'
        )
        operating_journal = self.env['account.journal'].sudo().search([
            ('type', '=', 'sale'),
            ('company_id', '=', operating_company.id)
        ], limit=1)
        
        invoice_line_ids = []
        # 根据差异的正负决定是增加还是减少
        if not operating_company.currency_id.is_zero(diff_amount_tax):
            quantity = 1.0 if diff_amount_tax > 0 else -1.0
            invoice_line_ids.append((0, 0, {
                'product_id': product_with_tax.id,
                'quantity': quantity,
                'price_unit': abs(diff_amount_tax) / (1 + sum(tax.amount/100.0 for tax in taxes)) if taxes else abs(diff_amount_tax),
                'name': f"Adjustment - {product_with_tax.name}",
                'account_id': income_account_tax.id,
                'tax_ids': [(6, 0, taxes.ids)] if taxes else []
            }))
        
        if not operating_company.currency_id.is_zero(diff_amount_notax):
            quantity = 1.0 if diff_amount_notax > 0 else -1.0
            invoice_line_ids.append((0, 0, {
                'product_id': product_without_tax.id,
                'quantity': quantity,
                'price_unit': abs(diff_amount_notax),
                'name': f"Adjustment - {product_without_tax.name}",
                'account_id': income_account_notax.id,
                'tax_ids': []
            }))
        
        refund = operating_company.currency_id.compare_amounts(diff_amount_tax + diff_amount_notax, 0) < 0
        if refund:
            for _, _, values in invoice_line_ids:
                values['quantity'] = -values['quantity']
        if invoice_line_ids:
            invoice_vals = {
                'move_type': 'out_refund' if refund else 'out_invoice',
                'partner_id': sales_company.partner_id.id,
                'company_id': operating_company.id,
                'journal_id': operating_journal.id,
                'invoice_date': settlement_date,
                'invoice_origin': 'Daily Settlement Adjustment',
                'invoice_line_ids': invoice_line_ids
            }
            adjustment_invoice = self.env['account.move'].with_company(operating_company.id).create(invoice_vals)
            adjustment_invoice.action_post()
            _logger.info(f"Created adjustment Invoice: {adjustment_invoice.id}")
            return adjustment_invoice
        return None
    
    def _create_settlement_adjustment_bill(self, sales_company, operating_company, settlement_date, diff_amount_tax, diff_amount_notax):
        """创建结算账单的adjustment（当存在已paid的结算账单时）"""
        product_with_tax_sales, expense_account_tax, supplier_taxes = self._get_product_and_accounts(
            sales_company, 'Daily Settlement Products with TAX', 'expense'
        )
        product_without_tax_sales, expense_account_notax, _ = self._get_product_and_accounts(
            sales_company, 'Daily Settlement Products without TAX', 'expense'
        )
        sales_journal = self.env['account.journal'].sudo().search([
            ('type', '=', 'purchase'),
            ('company_id', '=', sales_company.id)
        ], limit=1)
        
        invoice_line_ids = []
        # 根据差异的正负决定是增加还是减少
        if not operating_company.currency_id.is_zero(diff_amount_tax):
            quantity = 1.0 if diff_amount_tax > 0 else -1.0
            invoice_line_ids.append((0, 0, {
                'product_id': product_with_tax_sales.id,
                'quantity': quantity,
                'price_unit': abs(diff_amount_tax) / (1 + sum(tax.amount/100.0 for tax in supplier_taxes)) if supplier_taxes else abs(diff_amount_tax),
                'name': f"Adjustment - {product_with_tax_sales.name}",
                'account_id': expense_account_tax.id,
                'tax_ids': [(6, 0, supplier_taxes.ids)] if supplier_taxes else []
            }))
        
        if not operating_company.currency_id.is_zero(diff_amount_notax):
            quantity = 1.0 if diff_amount_notax > 0 else -1.0
            invoice_line_ids.append((0, 0, {
                'product_id': product_without_tax_sales.id,
                'quantity': quantity,
                'price_unit': abs(diff_amount_notax),
                'name': f"Adjustment - {product_without_tax_sales.name}",
                'account_id': expense_account_notax.id,
                'tax_ids': []
            }))
        
        refund = operating_company.currency_id.compare_amounts(diff_amount_tax + diff_amount_notax, 0) < 0
        if refund:
            for _, _, values in invoice_line_ids:
                values['quantity'] = -values['quantity']
        if invoice_line_ids:
            bill_vals = {
                'move_type': 'in_refund' if refund else 'in_invoice',
                'partner_id': operating_company.partner_id.id,
                'company_id': sales_company.id,
                'journal_id': sales_journal.id,
                'invoice_date': settlement_date,
                'invoice_origin': 'Daily Settlement Adjustment',
                'invoice_line_ids': invoice_line_ids
            }
            adjustment_bill = self.env['account.move'].with_company(sales_company.id).create(bill_vals)
            adjustment_bill.action_post()
            _logger.info(f"Created adjustment Bill: {adjustment_bill.id}")
            return adjustment_bill
        return None

    def _handle_invoice_state_change(self, target_date=None):
        """统一处理发票状态变化
        
        Args:
            target_date: 可选的日期参数，如果提供则使用此日期而不是发票的invoice_date
        """
        for record in self:
            # 处理销售发票和贷项通知单
            if record.move_type not in ['out_invoice', 'out_refund']:
                continue
            
            # 使用目标日期或发票的invoice_date
            processing_date = target_date or record.invoice_date
            _logger.info(f"_handle_invoice_state_change处理发票状态变化: {record.id} {record.name} {processing_date}")
            
            # 使用类级别的锁防止重复触发
            lock_key = f"invoice_state_{record.id}_{processing_date}"
            if lock_key in self._billing_update_locks:
                _logger.info(f"跳过重复的发票状态变化处理: {record.id} {record.name} (锁已存在)")
                continue
            
            # 设置锁
            self._billing_update_locks[lock_key] = True
            
            try:
                # 检查是否存在客户账单映射关系
                mapping = self.env['customer.billing.mapping'].search([
                    ('company_id', '=', record.company_id.id),
                    ('partner_id', '=', record.partner_id.id),
                    ('active', '=', True)
                ], limit=1)
                
                if not mapping:
                    continue

                # 根据发票类型分别处理
                if record.move_type == 'out_invoice':
                    # 销售发票：使用原有的合并逻辑
                    _logger.info(f"处理销售发票，使用合并逻辑")
                    self._handle_sales_invoice_billing(record, mapping, processing_date)
                else:
                    # 贷项通知单：使用一一对应逻辑
                    _logger.info(f"处理贷项通知单，使用一一对应逻辑")
                    self._handle_credit_note_billing(record, mapping, processing_date)
                
                _logger.info(f"Completed billing update for invoice {record.name}")
                
            except OperationalError:
                raise
            except Exception as e:
                _logger.error(f"处理发票状态变化时发生错误: {str(e)}")
                # 记录错误但不中断流程
            finally:
                # 清除锁
                if lock_key in self._billing_update_locks:
                    del self._billing_update_locks[lock_key]

    def _handle_sales_invoice_billing(self, record, mapping, target_date=None):
        """处理销售发票的账单逻辑（原有的合并逻辑）"""
        billing_company = mapping.billing_company_id
        invoice_date = target_date or record.invoice_date
        
        if not invoice_date:
            _logger.info(f"处理销售发票失败，没有invoice_date")
            return
        
        # 使用映射中的billing_partner_id作为供应商ID
        vendor_partner_id = mapping.billing_partner_id.id
        billing_account_id = self._get_mapping_billing_account(mapping, billing_company).id
        
        # 查找现有的账单
        existing_bills = self.env['account.move'].sudo().search([
            ('company_id', '=', billing_company.id),
            ('move_type', '=', 'in_invoice'),
            ('invoice_date', '=', invoice_date),
            ('partner_id', '=', vendor_partner_id),
            ('invoice_origin', '=', 'Auto Billing'),
            ('state', 'in', ['draft', 'posted']),
        ])
        
        if existing_bills:
            # 分类账单：已付款和未付款
            paid_bills = []
            unpaid_bills = []
            
            for bill in existing_bills:
                if bill.amount_residual < bill.amount_total:
                    paid_bills.append(bill)
                else:
                    unpaid_bills.append(bill)
            
            # 处理未付款账单
            if unpaid_bills:
                if len(unpaid_bills) > 1:
                    # 保留第一个未付款账单，删除其他的
                    for bill in unpaid_bills[1:]:
                        if bill.state == 'posted':
                            for line in bill.line_ids:
                                if line.reconciled:
                                    line.remove_move_reconcile()
                            bill.button_draft()
                        bill.unlink()
                
                # 更新第一个未付款账单
                existing_bill = unpaid_bills[0]
                self._update_customer_billing_bill(billing_company, record, mapping, existing_bill, paid_bills, invoice_date)
            else:
                self._update_customer_billing_bill(billing_company, record, mapping, False, paid_bills, invoice_date)
        else:
            # 如果没有现有账单，创建新的
            self._update_customer_billing_bill(billing_company, record, mapping, False, [], invoice_date)

    def _handle_credit_note_billing(self, record, mapping, target_date=None):
        """处理贷项通知单的账单逻辑（一一对应逻辑）"""
        billing_company = mapping.billing_company_id
        invoice_date = target_date or record.invoice_date
        
        if not invoice_date:
            _logger.info(f"处理贷项通知单失败，没有invoice_date")
            return
        
        # 使用映射中的billing_partner_id作为供应商ID
        vendor_partner_id = mapping.billing_partner_id.id
        
        # 检查是否已经存在对应的退款单
        existing_credit_bill = self.env['account.move'].sudo().search([
            ('company_id', '=', billing_company.id),
            ('move_type', '=', 'in_refund'),  # 门店端对应的是退款单，不是账单
            ('invoice_date', '=', invoice_date),
            ('partner_id', '=', vendor_partner_id),
            ('invoice_origin', '=', 'Auto Billing Credit Note'),
            ('ref', '=', record.name),  # 通过源文档号码匹配
            ('state', 'in', ['draft', 'posted']),
        ], limit=1)
        
        # 计算该贷项通知单的金额
        credit_tax_amount = 0
        credit_notax_amount = 0
        
        for line in record.invoice_line_ids:
            if line.tax_ids and any(tax.amount > 0 for tax in line.tax_ids):
                credit_tax_amount += line.price_total
            else:
                credit_notax_amount += line.price_total
        
        if existing_credit_bill:
            # 检查金额是否一致
            expected_total = credit_tax_amount + credit_notax_amount
            current_total = abs(existing_credit_bill.amount_total)  # 取绝对值，因为是负数
            
            _logger.info(f"Credit note {record.name}: expected={expected_total}, current={current_total}")
            
            if abs(expected_total - current_total) > 0.01:  # 允许小数点精度误差
                _logger.info(f"Amount mismatch for credit note {record.name}, updating refund {existing_credit_bill.id}")
                # 金额不一致，需要更新
                self._update_credit_note_refund(existing_credit_bill, record, credit_tax_amount, credit_notax_amount, mapping)
            else:
                _logger.info(f"Credit note {record.name} refund {existing_credit_bill.id} already exists with correct amount")
        else:
            # 不存在对应退款单，创建新的
            _logger.info(f"Creating new refund for credit note {record.name}")
            self._create_credit_note_refund(record, credit_tax_amount, credit_notax_amount, 
                                        billing_company, vendor_partner_id, invoice_date, mapping)

    def _get_customer_billing_bill(self, company, partner_id, origin, date):
        """查询客户账单"""
        return self.env['account.move'].sudo().search([
            ('company_id', '=', company.id),
            ('move_type', '=', 'in_invoice'),
            ('invoice_date', '=', date),
            ('partner_id', '=', partner_id),
            ('invoice_origin', '=', origin),
            ('state', '=', 'draft'),
        ], limit=1)

    def _get_mapping_billing_account(self, mapping, billing_company):
        """Get billing account from mapping and validate company."""
        mapping = mapping.sudo()
        billing_company = billing_company.sudo()
        account = mapping.chart_of_account_id.sudo()
        if not account:
            raise UserError(
                "Please configure Chart of Account on billing mapping "
                f"for customer {mapping.partner_id.display_name}."
            )
        if account.company_id != billing_company:
            raise UserError(
                "Configured Chart of Account does not belong to billing company "
                f"{billing_company.display_name}."
            )
        return account

    def _update_customer_billing_bill(self, billing_company, invoice, mapping, existing_bill, paid_bills=None, target_date=None):
        """更新客户账单（仅处理销售发票的合并账单逻辑，不处理贷项通知单）"""
        invoice_date = target_date or invoice.invoice_date
        
        # 处理销售发票的合并账单逻辑
        _logger.info(f"发票 {invoice.id} 状态: {invoice.state}，处理销售发票的合并账单逻辑")
        
        # 获取销售发票
        sales_invoices = self.env['account.move'].sudo().search([
            ('company_id', '=', invoice.company_id.id),
            ('invoice_date', '=', invoice_date),
            ('partner_id', '=', invoice.partner_id.id),
            ('move_type', '=', 'out_invoice'),  # 只查询销售发票
            ('state', '=', 'posted'),
        ])
        
        _logger.info(f"找到 {len(sales_invoices)} 张销售发票，将使用合并逻辑处理")
        
        # 使用映射中的billing_partner_id作为供应商ID
        vendor_partner_id = mapping.billing_partner_id.id
        billing_account_id = self._get_mapping_billing_account(mapping, billing_company).id
        
        # 扣减已付款账单的金额
        paid_amount_tax_bill = 0
        paid_amount_notax_bill = 0
        
        if paid_bills:
            _logger.info(f"Considering {len(paid_bills)} paid bills in calculation")
            for paid_bill in paid_bills:
                bill_tax_amount = 0
                bill_notax_amount = 0
                for line in paid_bill.invoice_line_ids:
                    if line.tax_ids and any(tax.amount > 0 for tax in line.tax_ids):
                        bill_tax_amount += line.price_total
                        paid_amount_tax_bill += line.price_total
                    else:
                        bill_notax_amount += line.price_total
                        paid_amount_notax_bill += line.price_total
                _logger.info(f"Paid bill {paid_bill.id}: tax_amount={bill_tax_amount}, notax_amount={bill_notax_amount}")
        
        # 计算销售发票的金额（正数）
        sales_amount_tax = 0
        sales_amount_notax = 0
        
        for sales_invoice in sales_invoices:
            for line in sales_invoice.invoice_line_ids:
                if line.tax_ids and any(tax.amount > 0 for tax in line.tax_ids):
                    sales_amount_tax += line.price_total
                else:
                    sales_amount_notax += line.price_total
        
        # 销售发票的净额计算
        total_amount_tax_bill = sales_amount_tax - paid_amount_tax_bill
        total_amount_notax_bill = sales_amount_notax - paid_amount_notax_bill
        
        _logger.info(f"销售发票金额 - 含税: {sales_amount_tax}, 不含税: {sales_amount_notax}")
        
        _logger.info(f"最终合并账单金额 - 含税: {total_amount_tax_bill}, 不含税: {total_amount_notax_bill}")
        
        # 获取产品和账户信息（与创建新账单时相同）
        product_with_tax, expense_account_tax, supplier_taxes = self._get_product_and_accounts(
            billing_company, 'Daily Settlement Products with TAX', 'expense'
        )
        product_without_tax, expense_account_notax, _ = self._get_product_and_accounts(
            billing_company, 'Daily Settlement Products without TAX', 'expense'
        )
        
        # 使用锁机制防止并发创建重复账单
        with self.env.cr.savepoint():
            # 如果存在现有账单，直接更新它
            if existing_bill:
                _logger.info(f"Updating existing Customer Bill: {existing_bill.id}")
                
                # 准备新的账单行
                invoice_line_ids = []
                
                # 只有当含税金额大于0时才添加含税行
                if total_amount_tax_bill > 0:
                    invoice_line_ids.append((0, 0, {
                        'product_id': product_with_tax.id,
                        'quantity': 1.0,
                        'price_unit': total_amount_tax_bill / (1 + sum(tax.amount/100.0 for tax in supplier_taxes)) if supplier_taxes else total_amount_tax_bill,
                        'name': product_with_tax.name,
                        'account_id': billing_account_id,
                        'tax_ids': [(6, 0, supplier_taxes.ids)] if supplier_taxes else []
                    }))
                    _logger.info(f"Adding tax line with amount: {total_amount_tax_bill}")
                
                # 只有当不含税金额大于0时才添加不含税行
                if total_amount_notax_bill > 0:
                    invoice_line_ids.append((0, 0, {
                        'product_id': product_without_tax.id,
                        'quantity': 1.0,
                        'price_unit': total_amount_notax_bill,
                        'name': product_without_tax.name,
                        'account_id': billing_account_id,
                        'tax_ids': []
                    }))
                    _logger.info(f"Adding non-tax line with amount: {total_amount_notax_bill}")
                
                # 如果没有有效的账单行，则删除账单
                if not invoice_line_ids:
                    _logger.info(f"No valid invoice lines, deleting existing bill: {existing_bill.id}")
                    bill_id = existing_bill.id
                    
                    # 根据账单状态采用不同的删除策略
                    if existing_bill.state == 'draft':
                        # Draft 账单：直接删除
                        _logger.info(f"Bill {bill_id} is draft, deleting directly")
                        existing_bill.unlink()
                    else:
                        # Posted 账单：需要先取消过账再删除
                        _logger.info(f"Bill {bill_id} is posted, need to unpost before deletion")
                        
                        # 先取消过账
                        existing_bill.button_draft()
                        _logger.info(f"Bill {bill_id} unposted to draft")
                        
                        # 然后删除
                        existing_bill.unlink()
                        _logger.info(f"Bill {bill_id} deleted after unposting")
                    
                    # 验证账单是否被成功删除
                    deleted_bill = self.env['account.move'].sudo().browse(bill_id)
                    if not deleted_bill.exists():
                        _logger.info(f"Bill {bill_id} successfully deleted")
                    else:
                        _logger.warning(f"Bill {bill_id} still exists after deletion attempt")
                    
                    return
                
                # 检查账单是否已付款
                bill_amount_residual = existing_bill.amount_residual
                bill_amount_total = existing_bill.amount_total
                
                if bill_amount_residual == bill_amount_total:
                    # 未付款账单：直接更新现有账单
                    _logger.info(f"Bill {existing_bill.id} is unpaid (residual: {bill_amount_residual}, total: {bill_amount_total}), updating directly")
                    
                    if existing_bill.state == 'draft':
                        # Draft 账单：直接替换所有行
                        _logger.info(f"Bill {existing_bill.id} is draft, directly replacing lines")
                        existing_bill.write({
                            'invoice_line_ids': [(6, 0, [])] + invoice_line_ids
                        })
                    else:
                        # Posted 账单：需要先取消过账，更新后再重新过账
                        _logger.info(f"Bill {existing_bill.id} is posted, need to unpost first")
                        
                        # 先取消过账
                        existing_bill.button_draft()
                        _logger.info(f"Bill {existing_bill.id} unposted to draft")
                        
                        # 替换账单行
                        existing_bill.write({
                            'invoice_line_ids': [(6, 0, [])] + invoice_line_ids
                        })
                        _logger.info(f"Bill {existing_bill.id} lines updated")
                        
                        # 重新过账
                        existing_bill.action_post()
                        _logger.info(f"Bill {existing_bill.id} reposted")
                else:
                    # 已付款账单：不能修改，需要创建调整账单
                    _logger.info(f"Bill {existing_bill.id} is paid/partially paid (residual: {bill_amount_residual}, total: {bill_amount_total}), creating adjustment bill")
                    
                    # 计算差异金额
                    current_bill_amount = bill_amount_total
                    new_calculated_amount = total_amount_tax_bill + total_amount_notax_bill
                    adjustment_amount = new_calculated_amount - current_bill_amount
                    
                    _logger.info(f"Current bill amount: {current_bill_amount}, new calculated amount: {new_calculated_amount}, adjustment needed: {adjustment_amount}")
                    
                    if abs(adjustment_amount) > 0.01:  # 避免浮点数精度问题
                        # 创建调整账单
                        adjustment_bill = self._create_adjustment_bill(
                            billing_company, mapping, invoice_date, adjustment_amount, 
                            total_amount_tax_bill, total_amount_notax_bill
                        )
                        _logger.info(f"Created adjustment bill: {adjustment_bill.id} with amount: {adjustment_amount}")
                    else:
                        _logger.info(f"No adjustment needed, amounts are equal")
                    
                    return
                _logger.info(f"Updated existing Customer Bill: {existing_bill.id} with {len(invoice_line_ids)} lines")
                return
            
            sales_journal = self.env['account.journal'].sudo().search([
                ('type', '=', 'purchase'),
                ('company_id', '=', billing_company.id)
            ], limit=1)
            
            # 使用映射中的billing_partner_id作为供应商
            vendor_partner_id = mapping.billing_partner_id.id
            
            # 准备账单行，只包含金额大于0的行
            invoice_line_ids = []
            
            # 只有当含税金额大于0时才添加含税行
            if total_amount_tax_bill > 0:
                invoice_line_ids.append((0, 0, {
                    'product_id': product_with_tax.id,
                    'quantity': 1.0,
                    'price_unit': total_amount_tax_bill / (1 + sum(tax.amount/100.0 for tax in supplier_taxes)) if supplier_taxes else total_amount_tax_bill,
                    'name': product_with_tax.name,
                    'account_id': billing_account_id,
                    'tax_ids': [(6, 0, supplier_taxes.ids)] if supplier_taxes else []
                }))
                _logger.info(f"Adding tax line with amount: {total_amount_tax_bill}")
            
            # 只有当不含税金额大于0时才添加不含税行
            if total_amount_notax_bill > 0:
                invoice_line_ids.append((0, 0, {
                    'product_id': product_without_tax.id,
                    'quantity': 1.0,
                    'price_unit': total_amount_notax_bill,
                    'name': product_without_tax.name,
                    'account_id': billing_account_id,
                    'tax_ids': []
                }))
                _logger.info(f"Adding non-tax line with amount: {total_amount_notax_bill}")
            
            # 创建销售发票对应的合并账单（如果有金额）
            if invoice_line_ids:
                bill_vals = {
                    'move_type': 'in_invoice',
                    'partner_id': vendor_partner_id,
                    'company_id': billing_company.id,
                    'journal_id': sales_journal.id,
                    'invoice_date': invoice_date,
                    'invoice_origin': 'Auto Billing',
                    'invoice_line_ids': invoice_line_ids
                }
                
                customer_bill = self.env['account.move'].with_company(billing_company.id).create(bill_vals)
                _logger.info(f"Created merged Customer Bill for sales invoices: {customer_bill.id} with {len(invoice_line_ids)} lines")
                
                # 自动确认新创建的合并账单
                try:
                    customer_bill.action_post()
                    _logger.info(f"Auto-confirmed merged Customer Bill: {customer_bill.id} to posted state")
                except OperationalError:
                    raise
                except Exception as e:
                    _logger.error(f"Failed to auto-confirm merged Customer Bill {customer_bill.id}: {str(e)}")
                    # 即使自动确认失败，也不影响账单创建

    def _create_credit_note_refund(self, credit_note, credit_tax_amount, credit_notax_amount,
                               billing_company, vendor_partner_id, invoice_date, mapping):
        """为贷项通知单创建对应的退款单"""
        # 获取产品和账户信息
        product_with_tax, expense_account_tax, supplier_taxes = self._get_product_and_accounts(
            billing_company, 'Daily Settlement Products with TAX', 'expense'
        )
        product_without_tax, expense_account_notax, _ = self._get_product_and_accounts(
            billing_company, 'Daily Settlement Products without TAX', 'expense'
        )
        
        # 获取采购日记账
        sales_journal = self.env['account.journal'].sudo().search([
            ('type', '=', 'purchase'),
            ('company_id', '=', billing_company.id)
        ], limit=1)
        
        # 准备贷项通知单的账单行
        credit_bill_lines = []
        billing_account_id = self._get_mapping_billing_account(mapping, billing_company).id
        
        if credit_tax_amount > 0:
            credit_bill_lines.append((0, 0, {
                'product_id': product_with_tax.id,
                'quantity': 1.0,  # 正数数量，表示减少费用
                'price_unit': credit_tax_amount / (1 + sum(tax.amount/100.0 for tax in supplier_taxes)) if supplier_taxes else credit_tax_amount,
                'name': f"Credit Note - {product_with_tax.name}",
                'account_id': billing_account_id,
                'tax_ids': [(6, 0, supplier_taxes.ids)] if supplier_taxes else []
            }))
        
        if credit_notax_amount > 0:
            credit_bill_lines.append((0, 0, {
                'product_id': product_without_tax.id,
                'quantity': 1.0,  # 正数数量，表示减少费用
                'price_unit': credit_notax_amount,
                'name': f"Credit Note - {product_without_tax.name}",
                'account_id': billing_account_id,
                'tax_ids': []
            }))
        
        if credit_bill_lines:
            # 创建贷项通知单对应的退款单
            credit_bill_vals = {
                'move_type': 'in_refund',  # 门店端对应的是退款单，不是账单
                'partner_id': vendor_partner_id,
                'company_id': billing_company.id,
                'journal_id': sales_journal.id,
                'invoice_date': invoice_date,
                'invoice_origin': 'Auto Billing Credit Note',
                'ref': credit_note.name,  # 设置源文档为贷项通知单号码
                'invoice_line_ids': credit_bill_lines
            }
            
            credit_refund = self.env['account.move'].with_company(billing_company.id).create(credit_bill_vals)
            _logger.info(f"Created Credit Note Refund: {credit_refund.id} for credit note {credit_note.name}")
            
            # 自动确认贷项通知单退款单
            try:
                credit_refund.action_post()
                _logger.info(f"Auto-confirmed Credit Note Refund: {credit_refund.id} to posted state")
            except OperationalError:
                raise
            except Exception as e:
                _logger.error(f"Failed to auto-confirm Credit Note Refund {credit_refund.id}: {str(e)}")
                # 即使自动确认失败，也不影响退款单创建
            
            return credit_refund

    def _update_credit_note_refund(self, existing_bill, credit_note, credit_tax_amount, credit_notax_amount, mapping):
        """更新贷项通知单对应的退款单（独立于销售发票的合并账单逻辑）"""
        # 获取产品和账户信息
        billing_company = existing_bill.company_id
        product_with_tax, expense_account_tax, supplier_taxes = self._get_product_and_accounts(
            billing_company, 'Daily Settlement Products with TAX', 'expense'
        )
        product_without_tax, expense_account_notax, _ = self._get_product_and_accounts(
            billing_company, 'Daily Settlement Products without TAX', 'expense'
        )
        billing_account_id = self._get_mapping_billing_account(mapping, billing_company).id
        
        # 准备新的账单行
        credit_bill_lines = []
        
        if credit_tax_amount > 0:
            credit_bill_lines.append((0, 0, {
                'product_id': product_with_tax.id,
                'quantity': 1.0,  # 正数数量，表示减少费用
                'price_unit': credit_tax_amount / (1 + sum(tax.amount/100.0 for tax in supplier_taxes)) if supplier_taxes else credit_tax_amount,
                'name': f"Credit Note - {product_with_tax.name}",
                'account_id': billing_account_id,
                'tax_ids': [(6, 0, supplier_taxes.ids)] if supplier_taxes else []
            }))
        
        if credit_notax_amount > 0:
            credit_bill_lines.append((0, 0, {
                'product_id': product_without_tax.id,
                'quantity': 1.0,  # 正数数量，表示减少费用
                'price_unit': credit_notax_amount,
                'name': f"Credit Note - {product_without_tax.name}",
                'account_id': billing_account_id,
                'tax_ids': []
            }))
        
        if credit_bill_lines:
            # 根据退款单状态采用不同的更新策略
            if existing_bill.state == 'draft':
                # Draft 退款单：直接替换所有行
                _logger.info(f"Credit Note Refund {existing_bill.id} is draft, directly replacing lines")
                existing_bill.write({
                    'invoice_line_ids': [(6, 0, [])] + credit_bill_lines
                })
            else:
                # Posted 退款单：需要先取消过账，更新后再重新过账
                _logger.info(f"Credit Note Refund {existing_bill.id} is posted, need to unpost first")
                
                # 先取消过账
                existing_bill.button_draft()
                _logger.info(f"Credit Note Refund {existing_bill.id} unposted to draft")
                
                # 替换退款单行
                existing_bill.write({
                    'invoice_line_ids': [(6, 0, [])] + credit_bill_lines
                })
                _logger.info(f"Credit Note Refund {existing_bill.id} lines updated")
                
                # 重新过账
                existing_bill.action_post()
                _logger.info(f"Credit Note Refund {existing_bill.id} reposted")
            
            _logger.info(f"Updated Credit Note Refund: {existing_bill.id} for credit note {credit_note.name}")
        else:
            # 如果没有有效行，删除退款单
            _logger.info(f"No valid lines for credit note {credit_note.name}, deleting refund {existing_bill.id}")
            if existing_bill.state == 'posted':
                existing_bill.button_draft()
            existing_bill.unlink()

    def _set_next_sequence(self):
        if self.move_type == 'out_invoice':
            if not self.company_id.private_contact_only and not self.company_id.private_product_only and not self.company_id.is_virtual:
                _logger.info("销售公司使用virtual company序列号")
                # 检查前置条件
                invoices = self.env['account.move'].sudo().search([
                    ('company_id.is_virtual', '=', True),
                    ('invoice_user_id', '=', 2),
                    ('payment_reference', '=', 'SO_SEQUENCE'),
                ], order='name desc')
                
                if not invoices or len(invoices) < 2:
                    raise UserError('No SO_SEQUENCE found for invoices (at least 2) in virtual company')

                toronto_timezone = pytz.timezone('America/Toronto')
                now_utc = datetime.utcnow().replace(tzinfo=pytz.utc)
                now_toronto = now_utc.astimezone(toronto_timezone)
            
                invoice = invoices[1]
                invoice.button_draft()
                invoice.write({
                    'name': 'draft',
                    'date': now_toronto
                })
                _logger.info(invoice.name)
                invoice._set_next_sequence()

                # 使用虚拟公司生成的序列号
                self.name = invoice.name
                _logger.info(self.name)
            else:
                _logger.info("非销售公司，使用自己的序列号")
                super(AccountInvoice, self)._set_next_sequence()
        else:
            super(AccountInvoice, self)._set_next_sequence()
            
    def _prepare_invoice_line_from_po_line(self, line):
        res = super(AccountInvoice,
                    self)._prepare_invoice_line_from_po_line(line)
        res.update({
            'secondary_qty': line.secondary_qty,
            'secondary_uom': line.secondary_uom.id,
        })
        return res

    def action_post(self):
        # 调用父类的 action_post 方法
        records = self.with_context(defer_daily_settlement=True)
        result = super(AccountInvoice, records).action_post()

        # 对于每个发票，将其日期设置为对应销售订单的订单日期
        for record in records:
            # 检查是否存在源销售订单
            if record.invoice_origin:
                sale_order = self.env['sale.order'].search([('name', '=', record.invoice_origin)], limit=1)
                if sale_order and sale_order.date_order:
                    # 将发票日期设置为销售订单的日期
                    # 考虑时区转换
                    # user_tz = self.env.user.tz or self.env.context.get('tz')
                    # if user_tz:
                    #     local = timezone(user_tz)
                    #     local_dt = local.localize(fields.Datetime.from_string(sale_order.date_order), is_dst=None)
                    #     utc_dt = local_dt.astimezone(timezone('UTC'))
                    #     record.write({
                    #         'invoice_date': utc_dt,
                    #         'invoice_date_due': utc_dt,
                    #     })
                    # else:
                    #     # 如果无法确定时区，则直接使用订单日期
                    
                    # UTC时间转换为多伦多时间
                    record.write({
                        'invoice_date': sale_order.date_order.astimezone(timezone('america/toronto')).date(),
                        'invoice_date_due': sale_order.date_order.astimezone(timezone('america/toronto')).date(),
                    })
        if not self.env.context.get('defer_daily_settlement'):
            self._update_daily_settlement()
        return result

class AccountInvoiceLine(models.Model):
    _inherit = "account.move.line"

    secondary_qty = fields.Float("Secondary QTY", digits='Product Unit of Measure')
    secondary_uom_id = fields.Many2one("uom.uom", 'Secondary UoM', compute='_compute_secondary_uom_id', store=True)
    secondary_uom_name = fields.Char("Secondary Unit", compute='_compute_secondary_uom_name', store=True)
    secondary_uom_enabled = fields.Boolean("Secondary UoM Enabled?", compute='_compute_secondary_uom_enabled', store=True)
    secondary_uom_rate = fields.Float( "Secondary Unit Rate", compute='_compute_secondary_uom_rate', store=True)
    secondary_uom_desc = fields.Char(string='Secondary Unit Desc', compute='_compute_secondary_uom_desc', store=True)
    description_with_counts = fields.Char(string='Item Description', compute='_compute_description_with_counts', store=True)

    @api.depends('product_id')
    def _compute_secondary_uom_id(self):
        for rec in self:
            if rec.product_id.secondary_uom_enabled and rec.product_id.secondary_uom_id:
                rec.secondary_uom_id = rec.product_id.secondary_uom_id.id
            # else:
            #     rec.secondary_uom_id = 

    @api.depends('product_id')
    def _compute_secondary_uom_name(self):
        for rec in self:
            if rec.product_id.secondary_uom_enabled:
                rec.secondary_uom_name = rec.product_id.secondary_uom_name
            else:
                rec.secondary_uom_name = ""

    @api.depends('product_id')
    def _compute_secondary_uom_rate(self):
        for rec in self:
            if rec.product_id.secondary_uom_enabled:
                rec.secondary_uom_rate = rec.product_id.secondary_uom_rate
            else:
                rec.secondary_uom_rate = 0.00

    @api.depends('product_id')
    def _compute_secondary_uom_enabled(self):
        for rec in self:
            rec.secondary_uom_enabled = rec.product_id.secondary_uom_enabled

                
    @api.depends('secondary_uom_enabled', 'product_uom_id', 'secondary_uom_id', 'secondary_uom_rate')
    def _compute_secondary_uom_desc(self):
        for rec in self:
            if rec.secondary_uom_enabled:
                rec.secondary_uom_desc = "%s (%s %s)" % (rec.secondary_uom_name, rec.secondary_uom_rate, rec.product_uom_id.name)
            else:
                rec.secondary_uom_desc = ""

    @api.depends('secondary_uom_enabled', 'secondary_qty')
    def _compute_description_with_counts(self):
        for rec in self:
            if rec.secondary_uom_enabled:
                rec.description_with_counts = "%s (%s %s)" % (rec.name, rec.secondary_qty, rec.secondary_uom_name)
            else:
                rec.description_with_counts = rec.name

    @api.onchange('secondary_qty')
    def onchange_secondary_qty(self):
        if self and self.secondary_uom_enabled and self.product_uom_id:
            if self.quantity:
                self.quantity = self.secondary_qty * self.secondary_uom_rate
            else:
                self.quantity = 0

    @api.onchange('product_id')
    def onchange_secondary_uom(self):
        if self:
            for rec in self:
                if rec.product_id:
                    if rec.product_id.secondary_uom_enabled and rec.product_id.secondary_uom_id:
                        rec.secondary_uom_id = rec.product_id.secondary_uom_id.id
                        rec.quantity = rec.secondary_qty * rec.product_id.secondary_uom_rate
                    else:
                        rec.secondary_qty = 0.0
                        rec.quantity = 0.0
                else:
                    rec.secondary_qty = 0.0
                    rec.quantity = 0.0
               
