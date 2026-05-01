# Homerow + Layers

## Main flow


```mermaid
flowchart TD
    A[Key event] --> B{Key down or key up?}

    B -->|Down| C{Is key a layer key?}

    C -->|Yes| D{Is sticky trigger active?<br/>Example: Space + LayerKey}
    D -->|Yes| E[Toggle / enable sticky layer]
    D -->|No| F[Enable layer while key is held]

    C -->|No| G{Is key ESC?}
    G -->|Yes| H{Is sticky layer active?}
    H -->|Yes| I[Disable sticky layer]
    H -->|No| J[Emit ESC]

    G -->|No| K{Is key a home-row modifier?}
    K -->|Yes| L[Start tap-hold timer]
    K -->|No| M{Is normal layer active<br/>or sticky layer active?}

    M -->|Yes| N{Is key mapped in active layer?}
    N -->|Yes| O[Emit mapped layer key]
    N -->|No| P[Emit original key]

    M -->|No| P

    B -->|Up| Q{Was key pending home-row mod?}
    Q -->|Yes| R{Held >= 150ms<br/>or used as chord?}
    R -->|Yes| S[Release modifier]
    R -->|No| T[Emit tap key]

    Q -->|No| U{Was key normal layer key?}
    U -->|Yes| V[Disable hold layer]
    U -->|No| W[Release original or mapped key]

    L --> X{Timer >= 150ms?}
    X -->|Yes| Y[Activate Ctrl / Shift / Alt]
    X -->|No| Z[Wait for key up or chord]

    E --> AA[Sticky layer remains active<br/>until ESC]
    F --> AB[Hold layer remains active<br/>until layer key is released]
