# Risk Snapshot

## Risk Classification

- Level: critical
- Reason: the change controls margin requirements for automated Binance futures orders and can affect other strategies sharing the same account and symbol.

## Primary Risk Areas

- Production impact: an incorrect regime or mapping can set excessive leverage or leave an entry at an unintended leverage.
- Data or schema risk: stale, gappy, duplicated, or incomplete BTC 6-hour bars can produce a wrong regime.
- Deployment/runtime risk: synchronous venue calls can delay S8 bar processing; a shared symbol can create cross-strategy leverage conflicts.
- Security or secrets risk: credentials must stay in mounted secrets and never enter logs, tests, or commits.
- User-facing regression risk: logs or dashboard metadata may claim a leverage target that Binance rejected.

## Required Controls

- Planning required: yes
- Tests required: yes; failing tests before production code, including exact S6 wrapper/shared-classifier parity and S8 failure paths
- Runtime verification required: yes; fresh BTC 6-hour data, calculated regime, and venue response
- Deployment verification required: yes; container health, logs, and Binance symbol configuration after an operator-approved restart
- Independent review required: yes for the specification; recommended for implementation before deployment

## Known Unknowns

- Unknown 1: overlap between S8 symbols and open positions owned by other strategies at a future regime transition.
- Unknown 2: venue behavior if margin type or leverage changes while another strategy has an open hedge-mode position on the same symbol.

## Stop Conditions

- Condition 1: BTC 6-hour history is insufficient, non-contiguous, stale, or extraction changes S6 output/log semantics for identical input.
- Condition 2: the target leverage cannot be confirmed before entry, any relevant test fails, or runtime verification shows a cross-strategy conflict.
