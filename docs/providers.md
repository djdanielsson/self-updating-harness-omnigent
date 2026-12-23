# Inference providers

Harness² uses the runner's model configuration in the CLI, terminal UI and Omnigent adapter. Set `H2_MODEL` to a model that supports the tools you need and `H2_BASE_URL` to the API prefix. Store `H2_API_KEY` through your runner's secret mechanism when the endpoint requires one.

| `H2_PROVIDER` | API prefix example | Request endpoint | API key header |
| --- | --- | --- | --- |
| `chat` (default) | `https://api.openai.com/v1` or a compatible gateway | `/chat/completions` | Bearer authorization |
| `responses` | `https://api.openai.com/v1` | `/responses` | Bearer authorization |
| `anthropic` | `https://api.anthropic.com/v1` | `/messages` | `x-api-key` |
| `ollama` | `http://127.0.0.1:11434/v1` | `/chat/completions` | Bearer authorization when configured |

Ollama uses its OpenAI-compatible API. Tool calling, images and reasoning depend on the selected model and endpoint. All adapters support streamed text and the runtime's function call and result messages. Native Responses requests are stateless and replay encrypted reasoning with tool results when the provider supplies it. The Anthropic adapter replays thinking blocks with tool results during the active model session.

For image-capable models, pass a Chat Completions user content list with `text` and `image_url` blocks. The native adapters convert that list to the provider's image format.

| Optional runner variable | Setting |
| --- | --- |
| `H2_CA_BUNDLE` | Path to a PEM file containing trusted CA certificates for the inference endpoint. |
| `H2_HEADERS` | JSON object mapping gateway header names to string values. The configured API key takes precedence over a matching custom authentication header. |
| `H2_REASONING_EFFORT` | `none`, `minimal`, `low`, `medium`, `high`, `xhigh`, or `max`. Use a value the model accepts. The Anthropic adapter uses adaptive thinking on Claude Opus and Sonnet 4.6 and newer, and extended-thinking budgets on earlier models. |
| `H2_MAX_OUTPUT_TOKENS` | Output limit to request from the model. Anthropic defaults to 8,192 output tokens. |
| `H2_CONTEXT_WINDOW` | Model context size in tokens. Set this to the limit your endpoint enforces. |
| `H2_MAX_RETRIES` | Additional attempts for transient HTTP and transport errors, from zero to five. The default is two. |
| `H2_REQUESTS_PER_MINUTE` | Pace requests and retries per model instance. Zero or unset disables pacing. |
| `H2_STREAM_USAGE` | Set to `1` to request usage in streams from a compatible Chat Completions endpoint. Defaults to enabled for Ollama and `api.openai.com`. |
| `H2_INPUT_COST_PER_MILLION`, `H2_OUTPUT_COST_PER_MILLION` | USD per million input or output tokens. Set both for a cost estimate based on reported usage. |

Harness² requires HTTPS for remote endpoints. Connections ignore ambient proxy settings and redirects. Retries use bounded exponential backoff within the request timeout. Streaming stops on transport failure once text has been delivered. Compatible providers must report token usage for Harness² to display it. The cost estimate uses configured rates for all reported input and output tokens, including cached tokens.
