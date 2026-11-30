import time
import json
import requests
import traceback
import sys
import random
from bs4 import BeautifulSoup
from django.core.exceptions import ValidationError
from django.utils.translation import gettext_lazy as _
from simo.conf import dynamic_settings
from simo.users.utils import get_current_user
from simo.core.models import RUN_STATUS_CHOICES_MAP, Component
from simo.core.utils.operations import OPERATIONS
from simo.core.middleware import get_current_instance
from simo.core.controllers import (
    BEFORE_SEND, BEFORE_SET, ControllerBase, TimerMixin,
)
from .gateways import AutomationsGatewayHandler
from .app_widgets import ScriptWidget
from .forms import (
    ScriptConfigForm, PresenceLightingConfigForm
)
from .state import get_current_state
from .serializers import UserSerializer


class Script(ControllerBase, TimerMixin):
    name = _("AI Script")
    base_type = 'script'
    gateway_class = AutomationsGatewayHandler
    app_widget = ScriptWidget
    config_form = ScriptConfigForm
    admin_widget_template = 'admin/controller_widgets/script.html'
    default_config = {'autostart': True, 'autorestart': True}
    default_value = 'stopped'
    masters_only = False

    def _validate_val(self, value, occasion=None):
        if occasion == BEFORE_SEND:
            if value not in ('start', 'stop'):
                raise ValidationError("Must be 'start' or 'stop'")
        elif occasion == BEFORE_SET:
            if value not in RUN_STATUS_CHOICES_MAP.keys():
                raise ValidationError(
                    "Invalid script controller status!"
                )
        return value

    def _prepare_for_send(self, value):
        if value == 'start':
            new_code = getattr(self.component, 'new_code', None)
            if new_code:
                self.component.new_code = None
                self.component.refresh_from_db()
                self.component.config['code'] = new_code
                self.component.save(update_fields=['config'])
        return value

    def _val_to_success(self, value):
        if value == 'start':
            return 'running'
        else:
            return 'stopped'

    def start(self, new_code=None):
        """Start the script process (optionally updating source code).

        Parameters:
        - new_code (str|None): Optional Python script to persist before start.
        """
        user = get_current_user()
        if new_code and (not user or user.is_master):
            self.component.new_code = new_code
        self.send('start')

    def play(self):
        """Alias for `start()` to harmonize with media-like controls."""
        return self.start()

    def stop(self):
        """Stop the running script process."""
        self.send('stop')

    def toggle(self):
        """Toggle script run state between running and stopped."""
        self.component.refresh_from_db()
        if self.component.value == 'running':
            self.send('stop')
        else:
            self.send('start')

    def ai_assistant(self, wish, current_code=None):
        """Request an AI-generated script for the given natural-language wish.

        Parameters:
        - wish (str): User intent in natural language.
        Returns: dict with status, generated script, and description.
        """
        try:
            request_data = {
                'hub_uid': dynamic_settings['core__hub_uid'],
                'hub_secret': dynamic_settings['core__hub_secret'],
                'instance_uid': get_current_instance().uid,
                'system_data': json.dumps(get_current_state()),
                'wish': wish,
                'current_code': current_code
            }
        except Exception as e:
            print(traceback.format_exc(), file=sys.stderr)
            return {'status': 'error', 'result': f"Internal error: {e}"}
        user = get_current_user()
        if user:
            request_data['current_user'] = UserSerializer(user, many=False).data
        try:
            response = requests.post(
                'https://simo.io/ai/scripts/',
                json=request_data, timeout=(5, 200)
            )
        except:
            return {'status': 'error', 'result': "Connection error"}

        if response.status_code != 200:
            content = response.content.decode()
            if '<html' in content:
                # Parse the HTML content
                soup = BeautifulSoup(response.content, 'html.parser')
                content = F"Server error {response.status_code}: {soup.title.string}"
            return {'status': 'error', 'result': content}

        return {
            'status': 'success',
            'result': response.json()['script'],
            'description': response.json()['description']
        }


class PresenceLighting(Script):
    masters_only = False
    name = _("Presence lighting")
    config_form = PresenceLightingConfigForm
    accepts_value = False

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # script specific variables
        self.sensors = {}
        self.condition_comps = {}
        self.light_org_values = {}
        self.light_send_values = {}
        self.is_on = False
        self.turn_off_task = None
        self.last_presence = 0
        self.hold_time = 60
        self.conditions = []
        self.expected_light_values = {}
        self._watched_lights = []
        self._watchers_unhealthy_since = None

        # Retry schedule is absolute offsets since the last desired-value change.
        # 1m, 2m, 5m, 10m, 20m, 40m, 80m, 160m
        self._light_retry_schedule = [
            60,
            120,
            300,
            600,
            1200,
            2400,
            4800,
            9600,
        ]

    def _value_is_true(self, value):
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            return value.strip().upper() in ('ON', 'TRUE', '1', 'YES')
        return bool(value)

    def _sensor_states_text(self):
        if not self.sensors:
            if self._is_sensorless_mode():
                return 'sensorless mode'
            return 'no active sensors'
        return ', '.join(
            f"{sensor}={self._value_is_true(sensor.value)}"
            for sensor in self.sensors.values()
        )

    def _configured_presence_sensor_ids(self):
        return self.component.config.get('presence_sensors') or []

    def _is_sensorless_mode(self):
        return not self._configured_presence_sensor_ids()

    def _conditions_match_mode(self):
        return self.component.config.get('conditions_match', 'all')

    def _presence_requirements_met(self, presence_values):
        if self._is_sensorless_mode():
            return True
        if not self.sensors:
            return False
        if self.component.config.get('act_on', 0) == 0:
            return any(presence_values)
        return all(presence_values)

    def _ensure_expected_light_value(self, light_id, expected_val):
        now = time.time()
        current = self.expected_light_values.get(light_id)
        if current and current.get('expected_val') == expected_val:
            return
        self.expected_light_values[light_id] = {
            'expected_val': expected_val,
            'started_at': now,
            'retry_index': 0,
        }

    # ------------------------------------------------------------------
    # Helpers for cooperative shutdown
    # ------------------------------------------------------------------
    @property
    def _stop_event(self):
        return getattr(self, 'exit_event', None)

    def _should_stop(self):
        event = self._stop_event
        return event.is_set() if event else False

    def _wait(self, seconds):
        event = self._stop_event
        if not event:
            time.sleep(seconds)
            return False
        return event.wait(seconds)

    def _cleanup_watchers(self):
        for sensor in self.sensors.values():
            try:
                sensor.on_change(None)
            except Exception:
                pass
        self.sensors.clear()

        for light in self._watched_lights:
            try:
                light.on_change(None)
            except Exception:
                pass
        self._watched_lights.clear()

        for comp in self.condition_comps.values():
            try:
                comp.on_change(None)
            except Exception:
                pass
        self.condition_comps.clear()

    def _ensure_watchers_alive(self):
        all_healthy = True
        for sensor in list(self.sensors.values()):
            try:
                all_healthy = sensor.ensure_on_change_transport() and all_healthy
            except Exception:
                all_healthy = False
                print(traceback.format_exc(), file=sys.stderr)

        for light in list(self._watched_lights):
            try:
                all_healthy = light.ensure_on_change_transport() and all_healthy
            except Exception:
                all_healthy = False
                print(traceback.format_exc(), file=sys.stderr)

        for comp in list(self.condition_comps.values()):
            try:
                all_healthy = comp.ensure_on_change_transport() and all_healthy
            except Exception:
                all_healthy = False
                print(traceback.format_exc(), file=sys.stderr)

        if all_healthy:
            if self._watchers_unhealthy_since:
                print("Watcher transport recovered.")
            self._watchers_unhealthy_since = None
            return

        now = time.time()
        if not self._watchers_unhealthy_since:
            self._watchers_unhealthy_since = now
            print("Watcher transport unhealthy. Waiting for automatic recovery.")
            return

        recovery_grace = 90
        if now - self._watchers_unhealthy_since >= recovery_grace:
            raise RuntimeError(
                f"Watcher transport unhealthy for {recovery_grace}s; "
                "failing script."
            )

    def _run(self):
        self.hold_time = self.component.config.get('hold_time', 0) * 10
        try:
            for id in self._configured_presence_sensor_ids():
                if self._should_stop():
                    break
                sensor = Component.objects.filter(id=id).first()
                if sensor:
                    sensor.on_change(self._on_sensor)
                    self.sensors[id] = sensor

            for light_params in self.component.config['lights']:
                if self._should_stop():
                    break
                light = Component.objects.filter(
                    id=light_params.get('light')
                ).first()
                if not light or not light.controller:
                    continue
                light.on_change(self._on_light_change)
                self._watched_lights.append(light)

            for condition in self.component.config.get('conditions', []):
                if self._should_stop():
                    break
                comp = Component.objects.filter(
                    id=condition.get('component', 0)
                ).first()
                if comp:
                    condition['component'] = comp
                    condition['condition_value'] = \
                        comp.controller._string_to_vals(condition['value'])
                    if condition['op'] != 'in':
                        condition['condition_value'] = \
                            condition['condition_value'][0]
                    self.conditions.append(condition)
                    comp.on_change(self._on_condition)
                    self.condition_comps[comp.id] = comp

            if self._is_sensorless_mode() and not self._should_stop():
                self._regulate()

            while not self._should_stop():
                self._ensure_watchers_alive()
                # Resend expected values if they have failed to reach
                # corresponding light
                now = time.time()
                for c_id, state in list(self.expected_light_values.items()):
                    expected_val = state.get('expected_val')
                    started_at = state.get('started_at')
                    retry_index = state.get('retry_index', 0)

                    if retry_index >= len(self._light_retry_schedule):
                        self.expected_light_values.pop(c_id, None)
                        continue

                    next_retry_at = started_at + self._light_retry_schedule[retry_index]
                    if now < next_retry_at:
                        continue

                    comp = Component.objects.filter(id=c_id).first()
                    if not comp:
                        self.expected_light_values.pop(c_id, None)
                        continue
                    if comp.value == expected_val:
                        self.expected_light_values.pop(c_id, None)
                        continue

                    print(
                        f"Resending [{expected_val}] to {comp} "
                        f"(retry {retry_index + 1}/{len(self._light_retry_schedule)})"
                    )
                    comp.send(expected_val)
                    state['retry_index'] = retry_index + 1
                    if state['retry_index'] >= len(self._light_retry_schedule):
                        self.expected_light_values.pop(c_id, None)
                self._regulate()
                if self._wait(random.randint(5, 15)):
                    break
        finally:
            self._cleanup_watchers()

    def _on_sensor(self, sensor=None):
        if sensor:
            self.sensors[sensor.id] = sensor
            print(f"Sensor change: {sensor} -> {sensor.value}")
            self._regulate(on_sensor=True)

    def _on_condition(self, condition_comp=None):
        if condition_comp:
            for condition in self.conditions:
                if condition['component'].id == condition_comp.id:
                    condition['component'] = condition_comp
            self._regulate(on_condition_change=True)

    def _on_light_change(self, light, actor=None):
        # Any light change cancels our retries (respect external changes).
        self.expected_light_values.pop(light.id, None)
        # change original value if it has been changed to something different
        if self.is_on and light.id in self.light_send_values:
            if light.value != self.light_send_values[light.id]:
                self.light_send_values[light.id] = light.value
                self.light_org_values[light.id] = light.value

    def _regulate(self, on_sensor=False, on_condition_change=False):
        sensor_states = self._sensor_states_text()
        presence_values = [
            self._value_is_true(sensor.value)
            for sensor in self.sensors.values()
        ]
        sensorless_mode = self._is_sensorless_mode()
        must_on = self._presence_requirements_met(presence_values)

        if must_on and on_sensor:
            print(f"Presence detected! Sensors: {sensor_states}")

        if must_on and not sensorless_mode:
            self.last_presence = 0

        condition_results = []
        immediate_condition_results = []
        if sensorless_mode and not self.conditions:
            activation_conditions_met = False
        else:
            activation_conditions_met = True

        for condition in self.conditions:

            comp = condition['component']

            op = OPERATIONS.get(condition.get('op'))
            if not op:
                continue

            condition_met = (
                comp.value in condition['condition_value']
                if condition['op'] == 'in'
                else op(comp.value, condition['condition_value'])
            )
            condition_results.append(condition_met)
            if condition.get('disengagement', 'immediate') == 'immediate':
                immediate_condition_results.append(condition_met)

        if condition_results:
            if self._conditions_match_mode() == 'any':
                activation_conditions_met = any(condition_results)
            else:
                activation_conditions_met = all(condition_results)

        # Latching conditions only gate activation. Once lights are on, only
        # immediate conditions can turn them off, using the same match mode.
        if immediate_condition_results:
            if self._conditions_match_mode() == 'any':
                maintenance_conditions_met = any(immediate_condition_results)
            else:
                maintenance_conditions_met = all(immediate_condition_results)
        else:
            maintenance_conditions_met = True

        if must_on and on_sensor and not activation_conditions_met:
            print(
                "Additional conditions are not met "
                f"(match: {self._conditions_match_mode()})."
            )

        if not self.is_on:
            if not must_on:
                return
            if not activation_conditions_met:
                return
            if on_condition_change and not sensorless_mode:
                return

            print("Turn the lights ON!")
            self.is_on = True
            self.light_org_values = {}
            self.light_send_values = {}
            for light_params in self.component.config['lights']:
                comp = Component.objects.filter(
                    id=light_params.get('light')
                ).first()
                if not comp or not comp.controller:
                    continue
                on_val = light_params['on_value']
                if (
                    comp.base_type == 'dimmer'
                    and isinstance(comp.value, (int, float))
                    and comp.value >= on_val
                ):
                    self.expected_light_values.pop(comp.id, None)
                    continue
                self.light_org_values[comp.id] = comp.value
                if type(comp.controller.default_value) == bool:
                    on_val = bool(on_val)
                print(f"Send {on_val} to {comp}!")
                self.light_send_values[comp.id] = on_val
                if comp.value != on_val:
                    self._ensure_expected_light_value(comp.id, on_val)
                comp.controller.send(on_val)
            return

        else:
            if not maintenance_conditions_met:
                print(
                    "Turning lights OFF because additional conditions are no "
                    f"longer met. Sensors: {sensor_states}"
                )
                return self._turn_it_off()
            if sensorless_mode:
                return
            if not any(presence_values):
                if not self.component.config.get('hold_time', 0):
                    print(
                        "No presence detected. Hold time disabled. "
                        f"Sensors: {sensor_states}"
                    )
                    return self._turn_it_off()

                if not self.last_presence:
                    self.last_presence = time.time()
                    print(
                        "No presence detected. Starting hold timer for "
                        f"{self.hold_time}s. Sensors: {sensor_states}"
                    )

                if self.hold_time and (
                    time.time() - self.hold_time > self.last_presence
                ):
                    print(
                        "No presence detected long enough. "
                        f"Hold time {self.hold_time}s elapsed. "
                        f"Sensors: {sensor_states}"
                    )
                    self._turn_it_off()


    def _turn_it_off(self):
        print("Turn the lights OFF!")
        self.is_on = False
        self.last_presence = 0
        for light_params in self.component.config['lights']:
            light_id = light_params.get('light')
            if light_id not in self.light_org_values:
                continue
            comp = Component.objects.filter(
                id=light_id
            ).first()
            if not comp or not comp.controller:
                continue
            try:
                off_val = int(light_params.get('off_value', 0))
            except:
                off_val = 0
            if off_val != 0:
                off_val = self.light_org_values.get(comp.id, 0)
            print(f"Send {off_val} to {comp}!")
            if comp.value != off_val:
                self._ensure_expected_light_value(comp.id, off_val)
            comp.send(off_val)


# TODO: Night lighting
#
# Lights: components (switches, dimmers)
# On value: 40
# Sunset offset (mins): negative = earlier, positive = later
# Save energy at night: 1 - 6 turn the lights completely off at night.
