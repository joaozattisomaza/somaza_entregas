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


class SomazaDeliveryTeam(models.Model):
    _name = "somaza.delivery.team"
    _description = "Dupla de Entrega / Montagem"
    _order = "name asc"

    name = fields.Char(string="Nome da Dupla", required=True)
    active = fields.Boolean(default=True)
    company_id = fields.Many2one(
        "res.company",
        string="Empresa",
        required=True,
        default=lambda self: self.env.company,
    )
    member_ids = fields.Many2many(
        "res.users",
        string="Entregadores / Montadores",
    )
    notes = fields.Char(string="Veículo / Observações")


class StockPicking(models.Model):
    _inherit = "stock.picking"

    somaza_service_type = fields.Selection(
        selection=[
            ("delivery_only", "Somente Entrega"),
            ("delivery_assembly", "Entrega + Montagem Inclusa"),
        ],
        string="Tipo de Serviço",
        default="delivery_only",
        tracking=True,
    )
    somaza_approval_state = fields.Selection(
        selection=[
            ("to_approve", "Aguardando Aprovação"),
            ("approved", "Aprovada"),
        ],
        string="Aprovação",
        default="to_approve",
        tracking=True,
        copy=False,
    )
    somaza_team_id = fields.Many2one(
        "somaza.delivery.team",
        string="Dupla Responsável",
        tracking=True,
        copy=False,
        group_expand="_group_expand_somaza_team_id",
        domain="[('company_id', 'in', [company_id, False])]",
    )

    @api.model
    def _group_expand_somaza_team_id(self, teams, domain, order=None):
        return self.env["somaza.delivery.team"].search(
            [("company_id", "in", [self.env.company.id, False]), ("active", "=", True)],
            order=order or "name asc",
        )
    somaza_approved_by = fields.Many2one(
        "res.users",
        string="Aprovado por",
        readonly=True,
        copy=False,
    )
    somaza_approved_at = fields.Datetime(
        string="Aprovado em",
        readonly=True,
        copy=False,
    )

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
    somaza_route_seq = fields.Integer(string="Ordem na Rota", default=10, copy=False)
    somaza_maps_url = fields.Char(
        string="Link Google Maps",
        compute="_compute_somaza_urls",
    )
    somaza_whatsapp_url = fields.Char(
        string="Link WhatsApp",
        compute="_compute_somaza_urls",
    )

    def _get_manual_address_str(self):
        parts = [
            part.strip()
            for part in (
                self.somaza_delivery_street,
                self.somaza_delivery_district,
                self.somaza_delivery_city,
                self.somaza_delivery_state,
                self.somaza_delivery_zip,
            )
            if part and part.strip()
        ]
        return ", ".join(parts)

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
            addr = picking._get_manual_address_str()
            picking.somaza_maps_url = (
                f"https://www.google.com/maps/search/?api=1&query={quote_plus(addr)}"
                if addr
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

    def _check_delivery_manager(self):
        if self.env.su:
            return
        if not (
            self.env.user.has_group("stock.group_stock_manager")
            or self.env.user.has_group("base.group_system")
        ):
            raise UserError(
                _("Apenas administradores ou gerentes podem aprovar ou atribuir duplas nas entregas.")
            )

    def write(self, vals):
        if "somaza_approval_state" in vals or "somaza_team_id" in vals or "somaza_route_seq" in vals:
            self._check_delivery_manager()
        return super().write(vals)

    def action_approve_delivery(self):
        self._check_delivery_manager()
        self.write(
            {
                "somaza_approval_state": "approved",
                "somaza_approved_by": self.env.user.id,
                "somaza_approved_at": fields.Datetime.now(),
            }
        )

    def action_reopen_approval(self):
        self._check_delivery_manager()
        self.write(
            {
                "somaza_approval_state": "to_approve",
                "somaza_approved_by": False,
                "somaza_approved_at": False,
            }
        )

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
    somaza_team_id = fields.Many2one(
        "somaza.delivery.team",
        string="Dupla Responsável",
        domain="[('company_id', 'in', [company_id, False])]",
    )
    somaza_n8n_notified = fields.Boolean(string="Clientes Notificados", readonly=True)
    somaza_route_maps_url = fields.Char(
        string="Rota no Google Maps",
        compute="_compute_somaza_route_maps_url",
    )

    @api.depends(
        "picking_ids.somaza_route_seq",
        "picking_ids.somaza_delivery_street",
        "picking_ids.somaza_delivery_district",
        "picking_ids.somaza_delivery_city",
        "picking_ids.somaza_delivery_state",
        "picking_ids.somaza_delivery_zip",
    )
    def _compute_somaza_route_maps_url(self):
        for batch in self:
            ordered = batch.picking_ids.sorted(key=lambda p: (p.somaza_route_seq, p.id))
            stops = [addr for addr in (p._get_manual_address_str() for p in ordered) if addr]
            if not stops:
                batch.somaza_route_maps_url = False
                continue
            comp = batch.company_id
            origin_parts = [
                part.strip()
                for part in (comp.street, comp.city, comp.state_id.code or comp.state_id.name, comp.zip)
                if part and part.strip()
            ]
            if not origin_parts and len(stops) == 1:
                batch.somaza_route_maps_url = (
                    f"https://www.google.com/maps/search/?api=1&query={quote_plus(stops[0])}"
                )
                continue
            origin = ", ".join(origin_parts) if origin_parts else stops[0]
            destination = stops[-1]
            waypoints = (stops[:-1] if origin_parts else stops[1:-1])[:9]
            url = (
                f"https://www.google.com/maps/dir/?api=1"
                f"&origin={quote_plus(origin)}"
                f"&destination={quote_plus(destination)}"
            )
            if waypoints:
                url += f"&waypoints={quote_plus('|'.join(waypoints))}"
            batch.somaza_route_maps_url = url

    def action_open_route_maps(self):
        self.ensure_one()
        if not self.somaza_route_maps_url:
            raise UserError(_("Nenhuma entrega com endereço manual preenchido neste romaneio."))
        return {
            "type": "ir.actions.act_url",
            "url": self.somaza_route_maps_url,
            "target": "new",
        }

    @api.model_create_multi
    def create(self, vals_list):
        batches = super().create(vals_list)
        for batch in batches:
            if batch.somaza_team_id and batch.picking_ids:
                batch.picking_ids.write({"somaza_team_id": batch.somaza_team_id.id})
        return batches

    def write(self, vals):
        res = super().write(vals)
        if "somaza_team_id" in vals or "picking_ids" in vals:
            for batch in self:
                if not batch.picking_ids:
                    continue
                if "somaza_team_id" in vals:
                    batch.picking_ids.write({"somaza_team_id": batch.somaza_team_id.id})
                elif batch.somaza_team_id:
                    todo = batch.picking_ids.filtered(
                        lambda p: p.somaza_team_id != batch.somaza_team_id
                    )
                    if todo:
                        todo.write({"somaza_team_id": batch.somaza_team_id.id})
        return res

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
