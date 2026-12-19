# vibecomfy: generated
# For hand-editing, run: python -m vibecomfy.cli copy-to-recipe <id>
# vibecomfy: surface=canonical
"""Auto-generated ready_template — use python -m vibecomfy.cli copy-to-recipe <id> for hand-editing."""
from __future__ import annotations

from vibecomfy.templates import InputSpec, OutputSpec, ReadyMetadata, new_workflow, node as raw_call, ref
from vibecomfy.workflow import VibeWorkflow
from vibecomfy.nodes.core import LoadAudio, SaveAudio


DEFAULT_SEED = 0
MODEL_NAME = 'facebook/sam-audio-large'


PUBLIC_INPUT_METADATA = {
    'model': InputSpec(node=ref('samaudiopipelineloader'), field='model_name', default=None, infer_type=False),
    'seed': InputSpec(node=ref('samaudiotextseparator'), field='seed', default=None, infer_type=False),
    'audio_ref': InputSpec(node=ref('loadaudio'), field='audio', default='input.wav', type='COMBO', required=True, media_semantics='audio', infer_type=False),
    'description': InputSpec(node=ref('samaudiotextseparator'), field='description', default='man speaking', infer_type=False),
}


READY_METADATA = ReadyMetadata.build(
    capability='audio',
    template_id='sam-audio-separation.api',
    inputs=PUBLIC_INPUT_METADATA,
    custom_node_packs={'ComfyUI-SAM-Audio': {'commit': '3cfbd03da3019c7252ba13efd5694b1b2ff487e5', 'url': 'https://github.com/ethanfel/ComfyUI-SAM-Audio.git', 'classes_used': ['SAMAudioPipelineLoader', 'SAMAudioTextSeparator'], 'pip_packages': [], 'status': 'discovered'}},
    provenance={'operation': 'imported', 'source_kind': 'raw_json', 'source_hash': 'sha256:c230cd0f9c799d4c82f9a397d606da3c6e5b4b8f20554de87fe4cddcbf59199a', 'workflow_shape': {'nodes': 5, 'runtime_nodes': 5, 'helper_nodes': 0, 'edges': 4, 'inputs': 2, 'outputs': 2}, 'output_mode': 'scratchpad', 'source_type': 'api', 'source_provenance': {'records': [], 'requirements': [], 'warnings': [], 'conflicts': [], 'version_pins': [], 'required_pack_slugs': [], 'aux_only': [], 'unprovenanced': [], 'core_slug_non_core': [], 'low_confidence': False}},
    source_ref='source.json',
    source_kind='raw_json',
    source_path='source.json',
    workflow_source_id='sam-audio-separation.api',
    workflow_source_type='api',
    raw_workflow_shape='api',
    source_provenance={'records': [], 'requirements': [], 'warnings': [], 'conflicts': [], 'version_pins': [], 'required_pack_slugs': [], 'aux_only': [], 'unprovenanced': [], 'core_slug_non_core': [], 'low_confidence': False},
    source_id='sam-audio-separation.api',
    source_type='api',
    source_workflow_path='source.json',
    source_hash='sha256:c230cd0f9c799d4c82f9a397d606da3c6e5b4b8f20554de87fe4cddcbf59199a',
    workflow_shape={'nodes': 5, 'runtime_nodes': 5, 'helper_nodes': 0, 'edges': 4, 'inputs': 2, 'outputs': 2},
    output_mode='scratchpad',
    artifact_class='open_draft',
    execution_ready=False,
    source_bundle={'format_version': 2, 'generation_id': '2c9309db99c0b5460b333a77e1f42564eac799b272094f13ae7de8618486f839', 'custody_digest': '03bc8e5698f7ab56ded97c65fa57ba29635e72aa1c65fb59869999249ff10d84'},
)

def build() -> VibeWorkflow:
    """Build the workflow (auto-generated)."""
    with new_workflow(READY_METADATA, source_path=__file__) as wf:

        samaudiopipelineloader = raw_call('SAMAudioPipelineLoader',
            _outputs=('pipeline',),
            attention_backend='pytorch',
            initial_device='cpu',
            model_name=MODEL_NAME,
            precision='auto',
        )

        loadaudio = LoadAudio(audio='input.wav')

        samaudiotextseparator = raw_call('SAMAudioTextSeparator',
            _outputs=('target', 'residual'),
            chunk_duration=10.0,
            chunk_overlap=1.0,
            description='man speaking',
            inference_steps=32,
            predict_spans=False,
            reranking_candidates=1,
            seed=DEFAULT_SEED,
            audio=loadaudio.out(0),
            pipeline=samaudiopipelineloader.out('pipeline'),
        )

        saveaudio = SaveAudio(
            filename_prefix='audio/sam_target',
            audio=samaudiotextseparator.out('target'),
        )

        saveaudio_2 = SaveAudio(
            filename_prefix='audio/sam_residual',
            audio=samaudiotextseparator.out('residual'),
        )

        return wf.finalize(PUBLIC_INPUT_METADATA, outputs=[
        OutputSpec(node=saveaudio, output_type='SaveAudio'),
        OutputSpec(node=saveaudio_2, output_type='SaveAudio'),
    ])
