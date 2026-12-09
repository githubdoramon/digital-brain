import json


class Code:
    def __call__(self, expected_output, output):
        try:
            expected = json.loads(expected_output) if isinstance(expected_output, str) else expected_output
            output = json.loads(output) if isinstance(output, str) else output
            if not isinstance(output, dict):
                raise ValueError("answer must be an object")
            if set(output) != {"confidence", *expected["contract"]}:
                raise ValueError("answer has missing or extra fields")
            confidence = output["confidence"]
            if type(confidence) not in (int, float) or not 0 <= confidence <= 1:
                raise ValueError("confidence must be between zero and one")
            for key, options in expected["contract"].items():
                value = output[key]
                if options is None:
                    if type(value) is not bool:
                        raise ValueError(key + " must be Boolean")
                elif not isinstance(value, str) or value not in options:
                    raise ValueError(key + " must use a supported label")
        except (ValueError, KeyError, TypeError) as error:
            return dict(passed=False, score=0.0, label="invalid", details=str(error))

        failures = [
            f"{key}: expected {expected_value!r}, got {output[key]!r}"
            for key, expected_value in expected["labels"].items()
            if output[key] != expected_value
        ]
        return dict(
            passed=not failures, score=float(not failures), label="incorrect" if failures else "correct",
            details="; ".join(failures) if failures else "All labelled decisions correct",
        )
