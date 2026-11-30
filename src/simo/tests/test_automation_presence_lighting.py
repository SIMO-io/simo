from unittest import mock

from django.http import QueryDict

from simo.core.models import Gateway, Zone, Component

from .base import BaseSimoTestCase, mk_instance


class PresenceLightingControllerTests(BaseSimoTestCase):
    def setUp(self):
        super().setUp()
        self.inst = mk_instance('inst-a', 'A')
        self.zone = Zone.objects.create(instance=self.inst, name='Z', order=0)
        self.auto_gw, _ = Gateway.objects.get_or_create(
            type='simo.automation.gateways.AutomationsGatewayHandler'
        )

        from simo.generic.gateways import DummyGatewayHandler
        from simo.generic.controllers import DummyBinarySensor
        from simo.automation.controllers import PresenceLighting

        self.dev_gw, _ = Gateway.objects.get_or_create(type=DummyGatewayHandler.uid)
        self.sensor = Component.objects.create(
            name='Motion',
            zone=self.zone,
            category=None,
            gateway=self.dev_gw,
            base_type='binary-sensor',
            controller_uid=DummyBinarySensor.uid,
            config={},
            meta={},
            value=False,
        )
        self.condition = Component.objects.create(
            name='Dark',
            zone=self.zone,
            category=None,
            gateway=self.dev_gw,
            base_type='binary-sensor',
            controller_uid=DummyBinarySensor.uid,
            config={},
            meta={},
            value=False,
        )
        self.script = Component.objects.create(
            name='Presence',
            zone=self.zone,
            category=None,
            gateway=self.auto_gw,
            base_type='script',
            controller_uid=PresenceLighting.uid,
            config={
                'presence_sensors': [self.sensor.id],
                'lights': [],
                'hold_time': 1,
                'act_on': 0,
            },
            meta={},
            value='stopped',
        )

    def _controller(self, sensor_value, *, is_on=True):
        from simo.automation.controllers import PresenceLighting

        self.sensor.value = sensor_value
        controller = PresenceLighting(self.script)
        controller.sensors = {self.sensor.id: self.sensor}
        controller.is_on = is_on
        controller.hold_time = 10
        return controller

    def test_true_sensor_does_not_timeout_into_false(self):
        controller = self._controller(True)

        with mock.patch.object(controller, '_turn_it_off') as turn_off:
            with mock.patch('simo.automation.controllers.time.time', return_value=100):
                controller._on_sensor(self.sensor)
            with mock.patch('simo.automation.controllers.time.time', return_value=500):
                controller._regulate()
            with mock.patch('simo.automation.controllers.time.time', return_value=511):
                controller._regulate()

        turn_off.assert_not_called()

    def test_logs_sensor_change_and_presence_detection(self):
        controller = self._controller(True)

        with mock.patch('builtins.print') as print_mock:
            with mock.patch('simo.automation.controllers.time.time', return_value=100):
                controller._on_sensor(self.sensor)

        printed = [' '.join(str(arg) for arg in call.args) for call in print_mock.call_args_list]
        self.assertTrue(
            any(f"Sensor change: {self.sensor} -> True" in line for line in printed)
        )
        self.assertTrue(
            any(
                "Presence detected! Sensors:" in line and str(self.sensor) in line
                for line in printed
            )
        )

    def test_logs_hold_timer_start_and_expiry_before_turning_off(self):
        controller = self._controller(False)

        with (
            mock.patch('builtins.print') as print_mock,
            mock.patch.object(controller, '_turn_it_off') as turn_off,
        ):
            with mock.patch('simo.automation.controllers.time.time', return_value=100):
                controller._on_sensor(self.sensor)
            with mock.patch('simo.automation.controllers.time.time', return_value=111):
                controller._regulate()

        printed = [' '.join(str(arg) for arg in call.args) for call in print_mock.call_args_list]
        self.assertTrue(
            any(f"Sensor change: {self.sensor} -> False" in line for line in printed)
        )
        self.assertTrue(
            any("Starting hold timer for 10s" in line for line in printed)
        )
        self.assertTrue(
            any("Hold time 10s elapsed" in line for line in printed)
        )
        turn_off.assert_called_once()

    def test_presence_only_controls_dimmers_below_the_on_value(self):
        from simo.generic.controllers import DummyDimmer

        lights = []
        for value in (5, 10, 50):
            light = Component.objects.create(
                name=f'Lamp at {value}%',
                zone=self.zone,
                gateway=self.dev_gw,
                base_type='dimmer',
                controller_uid=DummyDimmer.uid,
            )
            Component.objects.filter(pk=light.pk).update(value=value)
            lights.append(light)
        self.script.config['lights'] = [
            {'light': light.id, 'on_value': 10, 'off_value': off_value}
            for light, off_value in zip(lights, (1, 1, 0))
        ]
        controller = self._controller(True, is_on=False)
        controller._ensure_expected_light_value(lights[2].id, 0)

        with mock.patch.object(DummyDimmer, 'send', autospec=True) as send:
            controller._on_sensor(self.sensor)
            self.assertEqual(set(controller.expected_light_values), {lights[0].id})

            self.sensor.value = False
            with mock.patch('simo.automation.controllers.time.time', return_value=100):
                controller._on_sensor(self.sensor)
            with mock.patch('simo.automation.controllers.time.time', return_value=111):
                controller._regulate()

        self.assertEqual(
            [(call.args[0].component.id, call.args[1]) for call in send.call_args_list],
            [(lights[0].id, 10), (lights[0].id, 5)],
        )

    def test_sensorless_mode_turns_on_immediately_when_conditions_match(self):
        from simo.automation.controllers import PresenceLighting

        self.script.config.update({'presence_sensors': []})
        controller = PresenceLighting(self.script)
        self.condition.value = True
        controller.conditions = [{
            'component': self.condition,
            'op': '==',
            'condition_value': True,
            'value': 'ON',
        }]

        controller._on_condition(self.condition)

        self.assertTrue(controller.is_on)

    def test_sensorless_mode_turns_off_immediately_when_conditions_stop_matching(self):
        from simo.automation.controllers import PresenceLighting

        self.script.config.update({'presence_sensors': []})
        controller = PresenceLighting(self.script)
        controller.is_on = True
        controller.conditions = [{
            'component': self.condition,
            'op': '==',
            'condition_value': True,
            'value': 'ON',
        }]

        controller._on_condition(self.condition)

        self.assertFalse(controller.is_on)

    def test_latched_condition_does_not_turn_lights_off_when_it_stops_matching(self):
        controller = self._controller(True)
        controller.conditions = [{
            'component': self.condition,
            'op': '==',
            'condition_value': True,
            'value': 'ON',
            'disengagement': 'latch_until_off',
        }]

        controller._on_condition(self.condition)

        self.assertTrue(controller.is_on)

    def test_latched_condition_still_prevents_turning_lights_on(self):
        controller = self._controller(True, is_on=False)
        controller.conditions = [{
            'component': self.condition,
            'op': '==',
            'condition_value': True,
            'value': 'ON',
            'disengagement': 'latch_until_off',
        }]

        controller._on_sensor(self.sensor)

        self.assertFalse(controller.is_on)

    def test_any_conditions_mode_turns_on_when_one_condition_matches(self):
        self.script.config['conditions_match'] = 'any'
        self.condition.value = True
        controller = self._controller(True, is_on=False)
        controller.conditions = [
            {
                'component': self.condition,
                'op': '==',
                'condition_value': True,
                'value': 'ON',
            },
            {
                'component': self.sensor,
                'op': '==',
                'condition_value': False,
                'value': 'OFF',
            },
        ]

        controller._on_sensor(self.sensor)

        self.assertTrue(controller.is_on)

    def test_any_conditions_mode_does_not_turn_on_when_none_match(self):
        self.script.config['conditions_match'] = 'any'
        self.condition.value = False
        controller = self._controller(True, is_on=False)
        controller.conditions = [
            {
                'component': self.condition,
                'op': '==',
                'condition_value': True,
                'value': 'ON',
            },
            {
                'component': self.sensor,
                'op': '==',
                'condition_value': False,
                'value': 'OFF',
            },
        ]

        controller._on_sensor(self.sensor)

        self.assertFalse(controller.is_on)

    def test_any_conditions_mode_turns_off_when_none_match(self):
        self.script.config['conditions_match'] = 'any'
        self.condition.value = False
        controller = self._controller(True)
        controller.conditions = [
            {
                'component': self.condition,
                'op': '==',
                'condition_value': True,
                'value': 'ON',
            },
            {
                'component': self.sensor,
                'op': '==',
                'condition_value': False,
                'value': 'OFF',
            },
        ]

        controller._regulate()

        self.assertFalse(controller.is_on)

    def test_missing_match_mode_keeps_existing_all_conditions_behavior(self):
        self.condition.value = True
        controller = self._controller(True, is_on=False)
        controller.conditions = [
            {
                'component': self.condition,
                'op': '==',
                'condition_value': True,
                'value': 'ON',
            },
            {
                'component': self.sensor,
                'op': '==',
                'condition_value': False,
                'value': 'OFF',
            },
        ]

        controller._on_sensor(self.sensor)

        self.assertFalse(controller.is_on)

    def test_immediate_condition_still_turns_off_with_failed_latched_condition(self):
        controller = self._controller(True)
        controller.conditions = [
            {
                'component': self.condition,
                'op': '==',
                'condition_value': True,
                'value': 'ON',
                'disengagement': 'latch_until_off',
            },
            {
                'component': self.sensor,
                'op': '==',
                'condition_value': False,
                'value': 'OFF',
                'disengagement': 'immediate',
            },
        ]

        controller._regulate()

        self.assertFalse(controller.is_on)

    def test_ensure_watchers_alive_rebinds_all_registered_watchers(self):
        from simo.automation.controllers import PresenceLighting

        light = Component.objects.create(
            name='Lamp',
            zone=self.zone,
            category=None,
            gateway=self.dev_gw,
            base_type='switch',
            controller_uid='x',
            config={},
            meta={},
            value=False,
        )
        controller = PresenceLighting(self.script)
        controller.sensors = {self.sensor.id: self.sensor}
        controller._watched_lights = [light]
        controller.condition_comps = {self.condition.id: self.condition}

        with (
            mock.patch.object(self.sensor, 'ensure_on_change_transport', autospec=True) as sensor_watch,
            mock.patch.object(light, 'ensure_on_change_transport', autospec=True) as light_watch,
            mock.patch.object(self.condition, 'ensure_on_change_transport', autospec=True) as cond_watch,
        ):
            controller._ensure_watchers_alive()

        sensor_watch.assert_called_once_with()
        light_watch.assert_called_once_with()
        cond_watch.assert_called_once_with()

    def test_ensure_watchers_alive_fails_after_recovery_grace(self):
        from simo.automation.controllers import PresenceLighting

        controller = PresenceLighting(self.script)
        controller.sensors = {self.sensor.id: self.sensor}

        with (
            mock.patch.object(
                self.sensor,
                'ensure_on_change_transport',
                autospec=True,
                return_value=False,
            ),
            mock.patch('simo.automation.controllers.time.time', return_value=191),
        ):
            controller._watchers_unhealthy_since = 100
            with self.assertRaises(RuntimeError):
                controller._ensure_watchers_alive()


class PresenceLightingConfigFormTests(BaseSimoTestCase):
    def setUp(self):
        super().setUp()
        self.inst = mk_instance('inst-b', 'B')
        self.zone = Zone.objects.create(instance=self.inst, name='Z', order=0)
        self.auto_gw, _ = Gateway.objects.get_or_create(
            type='simo.automation.gateways.AutomationsGatewayHandler'
        )

        from simo.generic.gateways import DummyGatewayHandler
        from simo.generic.controllers import DummyBinarySensor
        from simo.automation.controllers import PresenceLighting

        self.dev_gw, _ = Gateway.objects.get_or_create(type=DummyGatewayHandler.uid)
        self.condition = Component.objects.create(
            name='Dark',
            zone=self.zone,
            category=None,
            gateway=self.dev_gw,
            base_type='binary-sensor',
            controller_uid=DummyBinarySensor.uid,
            config={},
            meta={},
            value=False,
        )
        self.script = Component.objects.create(
            name='Presence',
            zone=self.zone,
            category=None,
            gateway=self.auto_gw,
            base_type='script',
            controller_uid=PresenceLighting.uid,
            config={
                'presence_sensors': [self.condition.id],
                'lights': [],
                'hold_time': 1,
                'act_on': 0,
                'conditions': [],
            },
            meta={},
            value='stopped',
        )

    def test_presence_sensors_field_is_optional(self):
        from simo.automation.forms import PresenceLightingConfigForm

        form = PresenceLightingConfigForm(instance=self.script)

        self.assertFalse(form.fields['presence_sensors'].required)
        self.assertIn(
            'Leave empty to use conditions-only mode',
            form.fields['presence_sensors'].help_text,
        )

    def test_conditions_match_defaults_to_all_and_follows_conditions(self):
        from simo.automation.forms import PresenceLightingConfigForm

        form = PresenceLightingConfigForm(instance=self.script)
        fields = list(form.fields)

        self.assertEqual(form.fields['conditions_match'].initial, 'all')
        self.assertEqual(fields[fields.index('conditions') + 1], 'conditions_match')

    def test_sensorless_mode_requires_at_least_one_condition(self):
        from simo.automation.forms import PresenceLightingConfigForm

        data = QueryDict('', mutable=True)
        data.setlist('presence_sensors', [])
        data.update({
            'act_on': '0',
            'hold_time': '0',
            'conditions-TOTAL_FORMS': '0',
            'conditions-INITIAL_FORMS': '0',
            'conditions-MIN_NUM_FORMS': '0',
            'conditions-MAX_NUM_FORMS': '1000',
        })

        form = PresenceLightingConfigForm(data=data, instance=self.script)

        self.assertFalse(form.is_valid())
        self.assertIn('conditions', form.errors)

    def test_sensorless_mode_still_validates_when_sensor_field_is_absent_from_post(self):
        from simo.automation.forms import PresenceLightingConfigForm

        data = QueryDict('', mutable=True)
        data.update({
            'act_on': '0',
            'hold_time': '0',
            'conditions-TOTAL_FORMS': '0',
            'conditions-INITIAL_FORMS': '0',
            'conditions-MIN_NUM_FORMS': '0',
            'conditions-MAX_NUM_FORMS': '1000',
        })

        form = PresenceLightingConfigForm(data=data, instance=self.script)

        self.assertIn('presence_sensors', form.fields)
        self.assertFalse(form.is_valid())
        self.assertIn('conditions', form.errors)

    def test_sensorless_mode_allows_conditions_only_configuration(self):
        from simo.automation.forms import PresenceLightingConfigForm

        data = QueryDict('', mutable=True)
        data.setlist('presence_sensors', [])
        data.update({
            'act_on': '0',
            'hold_time': '0',
            'conditions_match': 'any',
            'conditions-TOTAL_FORMS': '1',
            'conditions-INITIAL_FORMS': '0',
            'conditions-MIN_NUM_FORMS': '0',
            'conditions-MAX_NUM_FORMS': '1000',
            'conditions-0-component': str(self.condition.id),
            'conditions-0-op': '==',
            'conditions-0-value': 'ON',
            'conditions-0-ORDER': '0',
        })

        form = PresenceLightingConfigForm(data=data, instance=self.script)

        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data['conditions_match'], 'any')
        saved = form.save(commit=False)
        self.assertEqual(saved.config['conditions_match'], 'any')
        self.assertEqual(
            form.cleaned_data['conditions'][0]['disengagement'], 'immediate'
        )

    def test_sensorless_mode_save_clears_existing_sensors_when_post_omits_field(self):
        from simo.automation.forms import PresenceLightingConfigForm

        data = QueryDict('', mutable=True)
        data.update({
            'act_on': '0',
            'hold_time': '0',
            'conditions-TOTAL_FORMS': '1',
            'conditions-INITIAL_FORMS': '0',
            'conditions-MIN_NUM_FORMS': '0',
            'conditions-MAX_NUM_FORMS': '1000',
            'conditions-0-component': str(self.condition.id),
            'conditions-0-op': '==',
            'conditions-0-value': 'ON',
            'conditions-0-ORDER': '0',
        })

        form = PresenceLightingConfigForm(data=data, instance=self.script)

        self.assertTrue(form.is_valid(), form.errors)
        saved = form.save(commit=False)
        self.assertEqual(saved.config['presence_sensors'], [])
        self.assertEqual(saved.config['conditions_match'], 'all')
