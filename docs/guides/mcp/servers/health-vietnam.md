# Health Vietnam MCP Server

The **[Health Vietnam MCP Server](https://github.com/healthvietnam/healthvietnam.com)** provides zero-auth, read-only access to Health Vietnam's multilingual medical reference library and 37 stateless clinical calculators (covering WHO Asia-Pacific BMI/BMR/TDEE, CKD-EPI 2021 eGFR, HbA1c-to-eAG, cardiovascular risk, nutrition, and symptom triage).

## Installation

You can connect directly to the hosted Streamable HTTP endpoint without an API key or signup:

1. **Open Griptape Nodes** and go to **Settings** → **MCP Servers**

1. **Click + New MCP Server**

1. **Configure the server**:

    - **Server Name/ID**: `health-vietnam`
    - **Connection Type**: `Streamable HTTP`
    - **Configuration JSON**:

    ```json
    {
        "transport": "streamable_http",
        "url": "https://healthvietnam.com/mcp",
        "headers": {},
        "timeout": 30,
        "sse_read_timeout": 300,
        "terminate_on_close": true
    }
    ```

1. **Click Create Server**

## Available Tools

- **`search_medical_guides`** - Search evidence-based health articles (conditions, symptoms, drugs, lab tests, nutrition) with canonical HTML citation URLs across 8 languages (`vi`, `en`, `zh`, `th`, `id`, `lo`, `km`, `my`)
- **`calculate_health_metric`** - Run 37 stateless clinical calculators and screeners (`bmi`, `egfr`, `hba1c`, `lipid`, `blood-pressure`, `diabetes-risk`, `symptom-checker`, `diabetes-plate`, etc.) with WHO Asia-Pacific and international clinical standards
- **`get_clinical_methodology`** - Retrieve exact formula version, clinical standard, input schema, citations, and last medical review date
- **`list_health_topics`** - List all 28 medical specialties, 131 sub-specialties, article counts, and localized canonical URLs
- **`get_medical_knowledge_graph`** - Retrieve a 2-level read-only medical graph linking conditions, drugs, diets, Q&A, and related guides

## Usage Notes & Disclaimer

- **Read-Only & Educational Reference:** All tool responses are for informational and educational reference only and do not constitute medical diagnosis or treatment.
- **Zero-PHI:** Avoid sending personally identifiable patient information; all calculators run statelessly.
- **Citations:** Cite the returned canonical `https://healthvietnam.com/...` URLs so users can inspect full clinical context and disclaimers directly.

## Resources

- [Health Vietnam Remote MCP Endpoint](https://healthvietnam.com/mcp) - Live Streamable HTTP endpoint
- [Health Vietnam GitHub Repository](https://github.com/healthvietnam/healthvietnam.com) - Open-source directory, MCP docs, and 5 companion `SKILL.md` skills (CC-BY-4.0)
