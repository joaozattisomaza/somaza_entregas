import re
from urllib.parse import quote_plus, urlparse

import psycopg2
import requests

from odoo import _, api, fields, models
from odoo.exceptions import UserError, ValidationError


def _normalize_br_phone(raw_phone):
    """Strip non-digits and prepend Brazil country code 55 for 10-11 digit numbers."""
    first = (raw_phone or "").split("/")[0].split(",")[0]
    digits = re.sub(r"\D", "", first).lstrip("0")
    if len(digits) < 10 or len(digits) > 13:
        return ""
    if len(digits) in (10, 11):
        return f"55{digits}"
    return digits


class StockPicking(models.Model):
    _inherit = "stock.picking"

    somaza_delivery_status = fields.Selection(
        selection=[
            ("pending", "Pendente"),
            ("out_for_delivery", "Em Rota"),
            ("delivered", "Entregue"),
            ("issue", "Ocorrência"),
        ],
        string="Status Entrega",
        default="pending",
        tracking=True,
    )
    somaza_receiver_name = fields.Char(string="Recebido por")
    somaza_delivery_photo = fields.Image(
        string="Foto / Comprovante",
        max_width=1280,
        max_height=1280,
        attachment=True,
    )
    somaza_delivery_notes = fields.Text(string="Obs. Entrega / Montagem")
    somaza_delivered_at = fields.Datetime(string="Entregue em", readonly=True)
    somaza_delivery_street = fields.Char(string="Endereço (Rua / Nº)")
    somaza_delivery_district = fields.Char(string="Bairro")
    somaza_delivery_city = fields.Char(string="Cidade")
    somaza_delivery_state = fields.Char(string="UF")
    somaza_delivery_zip = fields.Char(string="CEP")
    somaza_maps_url = fields.Char(
        string="Link Google Maps",
        compute="_compute_somaza_urls",
    )
    somaza_whatsapp_url = fields.Char(
        string="Link WhatsApp",
        compute="_compute_somaza_urls",
    )

    @api.depends(
        "somaza_delivery_street",
        "somaza_delivery_district",
        "somaza_delivery_city",
        "somaza_delivery_state",
        "somaza_delivery_zip",
        "partner_id.mobile",
        "partner_id.phone",
    )
    def _compute_somaza_urls(self):
        for picking in self:
            address_parts = [
                part.strip()
                for part in (
                    picking.somaza_delivery_street,
                    picking.somaza_delivery_district,
                    picking.somaza_delivery_city,
                    picking.somaza_delivery_state,
                    picking.somaza_delivery_zip,
                )
                if part and part.strip()
            ]
            picking.somaza_maps_url = (
                f"https://www.google.com/maps/search/?api=1&query={quote_plus(', '.join(address_parts))}"
                if address_parts
                else False
            )

            partner = picking.partner_id
            digits = (
                (_normalize_br_phone(partner.mobile) or _normalize_br_phone(partner.phone))
                if partner
                else ""
            )
            picking.somaza_whatsapp_url = f"https://wa.me/{digits}" if digits else False

    def action_mark_out_for_delivery(self):
        self.write({"somaza_delivery_status": "out_for_delivery"})

    def action_mark_delivered(self):
        self.write(
            {
                "somaza_delivery_status": "delivered",
                "somaza_delivered_at": fields.Datetime.now(),
            }
        )

    def action_mark_issue(self):
        self.write({"somaza_delivery_status": "issue"})

    def _open_url_action(self, url, missing_message):
        self.ensure_one()
        if not url:
            raise UserError(missing_message)
        return {
            "type": "ir.actions.act_url",
            "url": url,
            "target": "new",
        }

    def action_open_maps(self):
        return self._open_url_action(
            self.somaza_maps_url,
            _("Endereço de entrega manual incompleto para abrir no Google Maps."),
        )

    def action_open_whatsapp(self):
        return self._open_url_action(
            self.somaza_whatsapp_url,
            _("Cliente sem telefone/celular válido para WhatsApp."),
        )


class StockPickingBatch(models.Model):
    _inherit = "stock.picking.batch"

    somaza_route_name = fields.Char(string="Rota / Região")
    somaza_n8n_notified = fields.Boolean(string="Clientes Notificados", readonly=True)

    def action_notify_out_for_delivery(self):
        self.ensure_one()
        try:
            self.env.cr.execute(
                "SELECT id FROM stock_picking_batch WHERE id = %s FOR UPDATE NOWAIT",
                (self.id,),
            )
        except psycopg2.errors.LockNotAvailable as exc:
            raise UserError(
                _("Este romaneio já está sendo processado por outro usuário.")
            ) from exc
        self.invalidate_recordset(["somaza_n8n_notified"])
        if self.somaza_n8n_notified:
            raise UserError(_("Este romaneio já foi notificado."))

        config = (
            self.env["somaza.delivery.config"]
            .sudo()
            .search(
                [
                    ("company_id", "=", self.company_id.id),
                    ("active", "=", True),
                    ("n8n_webhook_url", "!=", False),
                ],
                limit=1,
            )
        )
        if not config:
            raise UserError(
                _("Nenhuma configuração de webhook n8n ativa para esta empresa.")
            )

        pickings = self.picking_ids.filtered(
            lambda p: p.picking_type_code == "outgoing"
            and p.state not in ("done", "cancel")
        )
        pending_pickings = pickings.filtered(
            lambda p: p.somaza_delivery_status == "pending"
        )

        headers = {"Content-Type": "application/json"}
        if config.n8n_webhook_token:
            headers["Authorization"] = f"Bearer {config.n8n_webhook_token}"

        template = config.message_template or ""
        deliveries = []
        seen_partners = set()
        notified_pickings = self.env["stock.picking"]
        for picking in pending_pickings:
            partner = picking.partner_id
            if not partner:
                continue
            phone = _normalize_br_phone(partner.mobile) or _normalize_br_phone(
                partner.phone
            )
            if not phone:
                continue
            notified_pickings |= picking
            if partner.id in seen_partners:
                continue
            seen_partners.add(partner.id)
            deliveries.append(
                {
                    "picking_id": picking.id,
                    "picking_name": picking.name,
                    "partner_id": partner.id,
                    "partner_name": partner.name or "",
                    "phone": phone,
                    "message": template.replace("{cliente}", partner.name or ""),
                }
            )

        if not deliveries:
            raise UserError(
                _("Nenhuma entrega elegível com telefone válido para notificar.")
            )

        payload = {
            "batch_id": self.id,
            "batch_name": self.name,
            "route": self.somaza_route_name or "",
            "deliveries": deliveries,
        }
        try:
            response = requests.post(
                config.n8n_webhook_url.strip(),
                json=payload,
                headers=headers,
                timeout=15,
            )
            response.raise_for_status()
        except requests.RequestException as exc:
            raise UserError(
                _("Erro ao enviar notificação para o n8n: %s") % exc
            ) from exc

        if notified_pickings:
            notified_pickings.write({"somaza_delivery_status": "out_for_delivery"})
        self.somaza_n8n_notified = True


class SomazaDeliveryConfig(models.Model):
    _name = "somaza.delivery.config"
    _description = "Configuração de Notificação de Entregas Somaza"

    name = fields.Char(
        string="Nome",
        required=True,
        default="Notificação de Entregas",
    )
    active = fields.Boolean(default=True)
    company_id = fields.Many2one(
        "res.company",
        string="Empresa",
        required=True,
        default=lambda self: self.env.company,
    )
    n8n_webhook_url = fields.Char(string="URL Webhook n8n")
    n8n_webhook_token = fields.Char(
        string="Token Webhook n8n",
        groups="stock.group_stock_manager,base.group_system",
    )
    message_template = fields.Text(
        string="Modelo de Mensagem",
        default="Olá {cliente}, seu pedido da Somaza Móveis saiu para entrega hoje!",
    )

    @api.constrains("n8n_webhook_url")
    def _check_n8n_webhook_url(self):
        for config in self:
            if not config.n8n_webhook_url:
                continue
            parsed = urlparse(config.n8n_webhook_url.strip())
            if parsed.scheme not in ("http", "https") or not parsed.netloc:
                raise ValidationError(
                    _(
                        "A URL do Webhook n8n deve começar com http:// ou https:// e conter um host válido."
                    )
                )

    @api.constrains("company_id", "active")
    def _check_single_active_per_company(self):
        for config in self:
            if not config.active:
                continue
            if self.sudo().search_count(
                [
                    ("id", "!=", config.id),
                    ("company_id", "=", config.company_id.id),
                    ("active", "=", True),
                ]
            ):
                raise ValidationError(
                    _("Já existe uma configuração de entrega ativa para esta empresa.")
                )
