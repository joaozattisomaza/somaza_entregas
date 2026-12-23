from unittest.mock import MagicMock, patch

import requests

from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests.common import TransactionCase

from ..models.entregas import _normalize_br_phone


class TestSomazaEntregas(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.state_sc = cls.env["res.country.state"].search(
            [("code", "=", "SC"), ("country_id.code", "=", "BR")], limit=1
        )
        cls.partner = cls.env["res.partner"].create(
            {
                "name": "Maria Silva",
                "street": "Rua das Flores, 100",
                "city": "Joinville",
                "state_id": cls.state_sc.id if cls.state_sc else False,
                "zip": "89201-000",
                "mobile": "(47) 99999-1234",
            }
        )
        cls.picking_type_out = cls.env.ref("stock.picking_type_out")
        cls.location_stock = cls.env.ref("stock.stock_location_stock")
        cls.location_customer = cls.env.ref("stock.stock_location_customers")

    def _create_outgoing_picking(self, partner=None):
        return self.env["stock.picking"].create(
            {
                "partner_id": (partner or self.partner).id,
                "picking_type_id": self.picking_type_out.id,
                "location_id": self.location_stock.id,
                "location_dest_id": self.location_customer.id,
            }
        )

    def test_urls_computation(self):
        picking = self._create_outgoing_picking()
        self.assertFalse(picking.somaza_maps_url)
        self.assertEqual(picking.somaza_whatsapp_url, "https://wa.me/5547999991234")

        picking.write(
            {
                "somaza_delivery_street": "Av. Brasil, 250",
                "somaza_delivery_city": "Chapecó",
                "somaza_delivery_state": "SC",
            }
        )
        self.assertIn("https://www.google.com/maps/search/?api=1&query=", picking.somaza_maps_url)
        self.assertIn("Chapec", picking.somaza_maps_url)
        self.assertNotIn("Joinville", picking.somaza_maps_url)

        self.partner.mobile = "+55 (47) 99999-1234"
        self.assertEqual(picking.somaza_whatsapp_url, "https://wa.me/5547999991234")

    def test_service_type_approval_and_teams(self):
        team = self.env["somaza.delivery.team"].create(
            {
                "name": "Dupla 01 - João e Carlos",
                "company_id": self.env.company.id,
            }
        )
        stock_user = self.env["res.users"].create(
            {
                "name": "Vendedor Entrega",
                "login": "vendedor_entrega_somaza",
                "groups_id": [(6, 0, [self.env.ref("stock.group_stock_user").id])],
            }
        )
        stock_manager = self.env["res.users"].create(
            {
                "name": "Gerente Entrega",
                "login": "gerente_entrega_somaza",
                "groups_id": [(6, 0, [self.env.ref("stock.group_stock_manager").id])],
            }
        )
        picking = self._create_outgoing_picking()
        picking.with_user(stock_user).write({"somaza_service_type": "delivery_assembly"})
        self.assertEqual(picking.somaza_service_type, "delivery_assembly")
        self.assertEqual(picking.somaza_approval_state, "to_approve")

        with self.assertRaises(UserError):
            picking.with_user(stock_user).action_approve_delivery()
        with self.assertRaises(UserError):
            picking.with_user(stock_user).write({"somaza_approval_state": "approved"})
        with self.assertRaises(UserError):
            picking.with_user(stock_user).write({"somaza_team_id": team.id})
        with self.assertRaises(UserError):
            picking.with_user(stock_user).write({"somaza_route_seq": 1})

        picking.with_user(stock_manager).write(
            {
                "somaza_team_id": team.id,
                "somaza_route_seq": 1,
                "somaza_delivery_street": "Rua A, 10",
                "somaza_delivery_city": "Xaxim",
            }
        )
        picking.with_user(stock_manager).action_approve_delivery()
        self.assertEqual(picking.somaza_approval_state, "approved")
        self.assertEqual(picking.somaza_approved_by, stock_manager)
        self.assertTrue(picking.somaza_approved_at)

        picking_2 = self._create_outgoing_picking()
        picking_2.with_user(stock_manager).write(
            {
                "somaza_route_seq": 2,
                "somaza_delivery_street": "Rua B, 20",
                "somaza_delivery_city": "Chapecó",
            }
        )
        batch = self.env["stock.picking.batch"].with_user(stock_manager).create(
            {
                "somaza_team_id": team.id,
                "picking_ids": [(6, 0, [picking.id, picking_2.id])],
            }
        )
        self.assertEqual(batch.somaza_team_id, team)
        self.assertEqual(picking_2.somaza_team_id, team)
        self.assertIn("https://www.google.com/maps/dir/?api=1", batch.somaza_route_maps_url)
        self.assertIn("Chapec", batch.somaza_route_maps_url)

    def test_action_mark_delivered(self):
        picking = self._create_outgoing_picking()
        self.assertEqual(picking.somaza_delivery_status, "pending")
        self.assertFalse(picking.somaza_delivered_at)

        picking.action_mark_delivered()
        self.assertEqual(picking.somaza_delivery_status, "delivered")
        self.assertTrue(picking.somaza_delivered_at)

    def test_action_mark_issue(self):
        picking = self._create_outgoing_picking()
        picking.action_mark_issue()
        self.assertEqual(picking.somaza_delivery_status, "issue")

    def test_normalize_br_phone_leading_zero_and_short(self):
        self.assertEqual(_normalize_br_phone("047999991234"), "5547999991234")
        self.assertEqual(_normalize_br_phone("12345"), "")
        self.assertEqual(_normalize_br_phone("0000000000"), "")
        self.assertEqual(
            _normalize_br_phone("(47) 99999-1234 / (47) 98888-7777"),
            "5547999991234",
        )
        self.assertEqual(
            _normalize_br_phone("47999991234, 47988887777"),
            "5547999991234",
        )
        self.assertEqual(_normalize_br_phone("55479999912345"), "")

    def test_invalid_webhook_url_raises_validation_error(self):
        with self.assertRaises(ValidationError):
            self.env["somaza.delivery.config"].create(
                {
                    "name": "Inválido",
                    "company_id": self.env.company.id,
                    "n8n_webhook_url": "ftp://invalid.local/hook",
                }
            )

    def test_batch_notify_out_for_delivery(self):
        self.env["somaza.delivery.config"].create(
            {
                "name": "Webhook Teste",
                "company_id": self.env.company.id,
                "n8n_webhook_url": "https://n8n.example.com/webhook/entregas",
                "n8n_webhook_token": "secret-token",
                "message_template": "Olá {cliente}, saiu para entrega!",
            }
        )
        picking_1 = self._create_outgoing_picking()
        picking_2 = self._create_outgoing_picking()
        batch = self.env["stock.picking.batch"].create(
            {
                "somaza_route_name": "Zona Norte",
                "picking_ids": [(6, 0, [picking_1.id, picking_2.id])],
            }
        )

        mock_response = MagicMock()
        mock_response.raise_for_status.return_value = None

        with patch(
            "odoo.addons.somaza_entregas.models.entregas.requests.post",
            return_value=mock_response,
        ) as mock_post:
            batch.action_notify_out_for_delivery()

        self.assertEqual(picking_1.somaza_delivery_status, "out_for_delivery")
        self.assertEqual(picking_2.somaza_delivery_status, "out_for_delivery")
        self.assertTrue(batch.somaza_n8n_notified)
        mock_post.assert_called_once()
        _, kwargs = mock_post.call_args
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer secret-token")
        self.assertEqual(kwargs["json"]["batch_id"], batch.id)
        self.assertEqual(kwargs["json"]["route"], "Zona Norte")
        self.assertEqual(len(kwargs["json"]["deliveries"]), 1)
        self.assertEqual(kwargs["json"]["deliveries"][0]["phone"], "5547999991234")
        self.assertEqual(
            kwargs["json"]["deliveries"][0]["message"],
            "Olá Maria Silva, saiu para entrega!",
        )
        with self.assertRaises(UserError):
            batch.action_notify_out_for_delivery()

    def test_batch_notify_as_stock_user_and_request_error(self):
        self.env["somaza.delivery.config"].create(
            {
                "name": "Webhook Operador",
                "company_id": self.env.company.id,
                "n8n_webhook_url": " https://n8n.example.com/webhook/entregas ",
                "n8n_webhook_token": "secret-token",
            }
        )
        stock_user = self.env["res.users"].create(
            {
                "name": "Operador Entrega",
                "login": "operador_somaza",
                "groups_id": [(6, 0, [self.env.ref("stock.group_stock_user").id])],
            }
        )
        picking = self._create_outgoing_picking()
        batch = self.env["stock.picking.batch"].create(
            {"picking_ids": [(6, 0, [picking.id])]}
        )

        mock_response = MagicMock()
        mock_response.raise_for_status.return_value = None
        with patch(
            "odoo.addons.somaza_entregas.models.entregas.requests.post",
            return_value=mock_response,
        ) as mock_post:
            batch.with_user(stock_user).action_notify_out_for_delivery()

        self.assertTrue(batch.somaza_n8n_notified)
        self.assertEqual(
            mock_post.call_args.args[0],
            "https://n8n.example.com/webhook/entregas",
        )

        batch_err = self.env["stock.picking.batch"].create(
            {"picking_ids": [(6, 0, [self._create_outgoing_picking().id])]}
        )
        with patch(
            "odoo.addons.somaza_entregas.models.entregas.requests.post",
            side_effect=requests.RequestException("timeout"),
        ):
            with self.assertRaises(UserError):
                batch_err.action_notify_out_for_delivery()
        self.assertFalse(batch_err.somaza_n8n_notified)

    def test_batch_notify_no_valid_phones_raises_user_error(self):
        self.env["somaza.delivery.config"].create(
            {
                "name": "Webhook Sem Telefone",
                "company_id": self.env.company.id,
                "n8n_webhook_url": "https://n8n.example.com/webhook/entregas",
            }
        )
        partner_no_phone = self.env["res.partner"].create({"name": "Sem Telefone"})
        picking = self._create_outgoing_picking(partner=partner_no_phone)
        batch = self.env["stock.picking.batch"].create(
            {"picking_ids": [(6, 0, [picking.id])]}
        )
        with self.assertRaises(UserError):
            batch.action_notify_out_for_delivery()
        self.assertFalse(batch.somaza_n8n_notified)

    def test_stock_user_cannot_write_config_or_read_token(self):
        config = self.env["somaza.delivery.config"].create(
            {
                "name": "Webhook Restrito",
                "company_id": self.env.company.id,
                "n8n_webhook_url": "https://n8n.example.com/webhook/entregas",
                "n8n_webhook_token": "secret-token",
            }
        )
        stock_user = self.env["res.users"].create(
            {
                "name": "Operador Restrito",
                "login": "operador_restrito_somaza",
                "groups_id": [(6, 0, [self.env.ref("stock.group_stock_user").id])],
            }
        )
        config_as_user = config.with_user(stock_user)
        with self.assertRaises(AccessError):
            config_as_user.write({"name": "Alterado"})
        with self.assertRaises(AccessError):
            _ = config_as_user.n8n_webhook_token

    def test_invalid_mobile_falls_back_to_valid_phone(self):
        self.env["somaza.delivery.config"].create(
            {
                "name": "Webhook Fallback",
                "company_id": self.env.company.id,
                "n8n_webhook_url": "https://n8n.example.com/webhook/entregas",
            }
        )
        partner = self.env["res.partner"].create(
            {
                "name": "Carlos Fallback",
                "mobile": "123",
                "phone": "(47) 3333-4444",
            }
        )
        picking = self._create_outgoing_picking(partner=partner)
        self.assertEqual(picking.somaza_whatsapp_url, "https://wa.me/554733334444")

        batch = self.env["stock.picking.batch"].create(
            {"picking_ids": [(6, 0, [picking.id])]}
        )
        mock_response = MagicMock()
        mock_response.raise_for_status.return_value = None
        with patch(
            "odoo.addons.somaza_entregas.models.entregas.requests.post",
            return_value=mock_response,
        ) as mock_post:
            batch.action_notify_out_for_delivery()

        self.assertEqual(
            mock_post.call_args.kwargs["json"]["deliveries"][0]["phone"],
            "554733334444",
        )

    def test_batch_notify_updates_only_pending_pickings(self):
        self.env["somaza.delivery.config"].create(
            {
                "name": "Webhook Pending Only",
                "company_id": self.env.company.id,
                "n8n_webhook_url": "https://n8n.example.com/webhook/entregas",
            }
        )
        delivered_partner = self.env["res.partner"].create(
            {
                "name": "João Entregue",
                "mobile": "(47) 98888-7777",
            }
        )
        no_phone_partner = self.env["res.partner"].create({"name": "Sem Telefone"})
        pending_picking = self._create_outgoing_picking()
        pending_no_phone = self._create_outgoing_picking(partner=no_phone_partner)
        delivered_picking = self._create_outgoing_picking(partner=delivered_partner)
        delivered_picking.action_mark_delivered()
        batch = self.env["stock.picking.batch"].create(
            {
                "picking_ids": [
                    (
                        6,
                        0,
                        [
                            pending_picking.id,
                            pending_no_phone.id,
                            delivered_picking.id,
                        ],
                    )
                ]
            }
        )

        mock_response = MagicMock()
        mock_response.raise_for_status.return_value = None
        with patch(
            "odoo.addons.somaza_entregas.models.entregas.requests.post",
            return_value=mock_response,
        ) as mock_post:
            batch.action_notify_out_for_delivery()

        deliveries = mock_post.call_args.kwargs["json"]["deliveries"]
        self.assertEqual(len(deliveries), 1)
        self.assertEqual(deliveries[0]["partner_id"], self.partner.id)
        self.assertEqual(pending_picking.somaza_delivery_status, "out_for_delivery")
        self.assertEqual(pending_no_phone.somaza_delivery_status, "pending")
        self.assertEqual(delivered_picking.somaza_delivery_status, "delivered")

    def test_action_open_maps_and_whatsapp(self):
        picking = self._create_outgoing_picking()
        maps_action = picking.action_open_maps()
        self.assertEqual(maps_action["type"], "ir.actions.act_url")
        self.assertIn("Joinville", maps_action["url"])
        wa_action = picking.action_open_whatsapp()
        self.assertEqual(wa_action["type"], "ir.actions.act_url")
        self.assertEqual(wa_action["url"], "https://wa.me/5547999991234")

        empty_partner = self.env["res.partner"].create({"name": "Sem Dados"})
        empty_picking = self._create_outgoing_picking(partner=empty_partner)
        with self.assertRaises(UserError):
            empty_picking.action_open_maps()
        with self.assertRaises(UserError):
            empty_picking.action_open_whatsapp()

    def test_multi_company_config_isolation(self):
        company_b = self.env["res.company"].create({"name": "Somaza Filial"})
        self.env["somaza.delivery.config"].create(
            {
                "name": "Webhook Filial",
                "company_id": company_b.id,
                "n8n_webhook_url": "https://n8n.example.com/webhook/filial",
            }
        )
        batch = self.env["stock.picking.batch"].create(
            {"picking_ids": [(6, 0, [self._create_outgoing_picking().id])]}
        )
        with self.assertRaises(UserError):
            batch.action_notify_out_for_delivery()

    def test_duplicate_active_config_raises_validation_error(self):
        self.env["somaza.delivery.config"].create(
            {
                "name": "Webhook Ativo 1",
                "company_id": self.env.company.id,
                "n8n_webhook_url": "https://n8n.example.com/webhook/1",
            }
        )
        with self.assertRaises(ValidationError):
            self.env["somaza.delivery.config"].create(
                {
                    "name": "Webhook Ativo 2",
                    "company_id": self.env.company.id,
                    "n8n_webhook_url": "https://n8n.example.com/webhook/2",
                }
            )
        inactive = self.env["somaza.delivery.config"].create(
            {
                "name": "Webhook Inativo",
                "active": False,
                "company_id": self.env.company.id,
                "n8n_webhook_url": "https://n8n.example.com/webhook/3",
            }
        )
        self.assertFalse(inactive.active)
