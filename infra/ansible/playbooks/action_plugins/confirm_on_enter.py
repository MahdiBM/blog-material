from ansible.errors import AnsiblePromptInterrupt, AnsiblePromptNoninteractive
from ansible.plugins.action import ActionBase

CANCEL_KEYS = tuple(bytes([key]) for key in range(256) if key not in b"\r\n")


class ActionModule(ActionBase):
    def run(self, tmp=None, task_vars=None):
        result = super().run(tmp, task_vars)
        _, args = self.validate_argument_spec(argument_spec={"prompt": {"type": "str", "required": True}})
        prompt = f"[{self._task.get_name()}]\n{args['prompt']}:"
        try:
            self._display.prompt_until(prompt, private=True, interrupt_input=CANCEL_KEYS)
            result["confirmed"] = True
        except (AnsiblePromptInterrupt, AnsiblePromptNoninteractive):
            result["confirmed"] = False
        return result
