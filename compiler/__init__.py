"""TrustLogic SLIR compiler package.

Sub-modules:
    errors          SlirCompileError + Chinese repair feedback
    schema_check    Minimal (dependency-free) JSON-Schema validator for our schemas
    slir_parser     Text SLIR -> canonical AST dict
    ast_check       Strict AST validation / normalisation / repeat expansion
    bytecode        Instruction codec, static bytecode analyser, disassembler
    codegen         AST -> bytecode lowering (shared backend for text and JSON)
    api             Public frozen API (compile_slir / compile_ast / ...)
    reference_vm    Independent Python reference VM + Safety Kernel
    templates       16 expert scenario templates (Chinese title/description)
"""

__all__ = ["errors", "schema_check", "slir_parser", "ast_check", "bytecode", "codegen", "api", "reference_vm"]
