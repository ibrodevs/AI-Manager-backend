from django.test import SimpleTestCase
from .catalog import contract
from .gateway import operations


class DeclaredContract(SimpleTestCase):
    def test_machine_contract_covers_real_current_registry_without_any_database_reads(self):
        c=contract()
        self.assertEqual(c['version'],1)
        self.assertEqual(len(c['functions']),27)
        self.assertEqual(set(c['functions']),set(operations()))
        booking=c['functions']['create_booking']
        self.assertTrue(booking['mutates'])
        self.assertEqual(booking['planFeature'],'calendar')
        self.assertEqual(booking['arguments']['properties']['resourceId']['format'],'uuid')
        self.assertIn('startsAt',booking['arguments']['required'])
        self.assertEqual(booking['result']['properties']['bookingId']['format'],'uuid')
        self.assertFalse(c['functions']['get_knowledge_base']['mutates'])
        for fn in c['functions'].values():
            for key in ('arguments','result'):
                self.assertEqual(fn[key]['type'],'object')
                self.assertIs(fn[key]['additionalProperties'],False)

    def test_isolated_gateway_prevents_legacy_text_route_using_network_provider(self):
        from unittest.mock import patch
        from core.llm import get_providers, LlmNotConfigured
        with self.settings(GATEWAY6_SYNTHETIC_ENABLED=True,AI_PRIMARY_PROVIDER="anthropic",
                           AI_FALLBACK_PROVIDER="",ANTHROPIC_API_KEY="synthetic-unused"):
            with patch("core.llm.AnthropicProvider") as network:
                with self.assertRaises(LlmNotConfigured):get_providers()
                network.assert_not_called()
