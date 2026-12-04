from _ctypes import alignment
from pathlib import Path
from PySide6 import QtWidgets, QtCore
from PySide6.QtOpenGLWidgets import QOpenGLWidget
import numpy as np
import moderngl
from config_modern import Config
from PIL import Image
import numpy as np
import time
from scipy.ndimage import binary_dilation

# Regiones donde se miden voltajes en el experimento de cerebro.
DEFAULT_VOLTAGE_ROIS = [
    (265, 65,  "R1"),
    (340, 180, "R2"),
    (260, 250, "R3"),
    (320, 400, "R4"),
    (280, 160, "R5"),
    (245, 370, "R6"),
    (265, 320, "R7"),
    (275, 460, "R8"),
    (225, 65,  "L1"),
    (120, 180, "L2"),
    (210, 250, "L3"),
    (145, 400, "L4"),
    (202, 140, "L5"),
    (217, 370, "L6"),
    (200, 320, "L7"),
    (200, 460, "L8"),
]
DEFAULT_VOLTAGE_ZONE_SIZE = 5

def load_shader_source(shader_file: str) -> str:
    """
    Lee el contenido de un archivo de shader
    """
    shader_path = Path(__file__).parent / shader_file
    try:
        with open(shader_path, 'r', encoding='utf-8') as f:
            return f.read()
    except FileNotFoundError:
        raise FileNotFoundError(f"Error Crítico: No se pudo encontrar el archivo de shader: {shader_path}")

class GridWidget(QOpenGLWidget):
    cursor_pos_changed = QtCore.Signal(int, int)  # Señal con coordenadas (x, y) del grid

    def __init__(self, config: Config):
        super().__init__()
        self.setMouseTracking(True)
        self.config = config

        self.ctx = None # Contexto de ModernGL
        # Programas de shaders
        self.display_program = None
        self.activate_cell_program = None
        self.fhn_program = None
        self.block_program = None
        self.no_diffusion_program = None
        # VAOs
        self.display_vao = None
        self.activate_cell_vao = None
        self.fhn_vao = None
        self.block_vao = None
        self.no_diffusion_vao = None
        # FBOs y Texturas
        self.fbos = []
        self.textures = []
        self.current_texture_idx = 0
        # Variables para zoom y paneo
        self.zoom_level = 1.0
        self.view_offset_x = self.config.grid_width / 2.0
        self.view_offset_y = self.config.grid_height / 2.0
        self.panning = False
        self.last_pan_pos = QtCore.QPointF()

        self._is_initialized = False
        self.brain_texture = None
        self.use_brain_texture = False
        self.show_brain_regions = False  # Toggle para visualizar regiones del cerebro
        self.show_brain_boundary = False  # Toggle para visualizar frontera gris/blanca
        self.show_voltage_rois = False  # Toggle para visualizar zonas de medida de voltaje
        self.no_diffusion_mask = None    # Textura separada para máscara de no-difusión
        self.no_diffusion_data = None    # Array numpy backing de la máscara
        self.voltage_roi_mask = None     # Textura 1 canal para overlay de ROIs
        self.voltage_roi_mask_data = None
        self.noise_pool = []          # Pool de texturas de ruido pre-generadas
        self.noise_pool_size = 8       # Número de texturas en el pool
        self.noise_pool_idx = 0

        self.time_accumulator = 0.0
        self.last_time = time.perf_counter()

        # Umbrales para deteccion de autoexcitacion
        self.u_on = 0.5   # Umbral para considerar una celula "excitada"
        self.u_dead = 0.05  # Si max(u) < u_dead, el sistema ha muerto

        # Elementos estructurantes para analisis de conectividad
        self._struct_3x3 = np.ones((3, 3), dtype=bool)
        # Disco radio 5 (11x11) para flood fill, conexiones diagonales permitidas
        yy, xx = np.ogrid[-5:6, -5:6]
        self._struct_bridge = (xx**2 + yy**2 <= 25).astype(bool)
        # Disco radio 15 (31x31), margen de seguridad para auto-excitacion
        # Celdas dentro de este margen del frente causal no se consideran autoexcitadas
        yy, xx = np.ogrid[-15:16, -15:16]
        self._struct_safety = (xx**2 + yy**2 <= 225).astype(bool)

        shape = (self.config.grid_height, self.config.grid_width)
        # prev_excited: celulas que estaban por encima de u_on en el analisis anterior
        self.prev_excited = np.zeros(shape, dtype=np.bool_)
        # ever_activated: True si la celula estuvo excitada 2 checks consecutivos (permanente, solo crece), asi se evitan
        # falsos positivos por ruido 
        self.ever_activated = np.zeros(shape, dtype=np.bool_)
        # reached: True si la celula esta conectada al seed a traves de ever_activated (flood fill, solo crece)
        self.reached = np.zeros(shape, dtype=np.bool_)
        # Flags de resultado
        self.auto_excited = False  # Se detecto autoexcitacion en algun momento
        self.hit_target = False    # La onda causal llego a la pared derecha
        self.system_dead = False   # Todo el sistema ha vuelto a reposo
        self._last_u_max = 1.0     # Ultimo max(u) leido, para detectar muerte

    def initializeGL(self):
        """
        Funcion para inicializar OpenGL y los shaders
        """
        try:
            self.ctx = moderngl.create_context()
            # Cargar los shaders
            vertex_source = load_shader_source("shaders/vertex.glsl")
            display_source = load_shader_source("shaders/display.glsl")
            activate_cell_source = load_shader_source("shaders/activate_cell.glsl")
            fhn_source = load_shader_source("shaders/fhn.glsl")
            block_source = load_shader_source("shaders/block_cell.glsl")
            no_diffusion_source = load_shader_source("shaders/no_diffusion.glsl")
            # Crear los programas de shaders
            self.display_program = self.ctx.program(vertex_shader=vertex_source, fragment_shader=display_source)
            self.activate_cell_program = self.ctx.program(vertex_shader=vertex_source, fragment_shader=activate_cell_source)
            self.fhn_program = self.ctx.program(vertex_shader=vertex_source, fragment_shader=fhn_source)
            self.block_program = self.ctx.program(vertex_shader=vertex_source, fragment_shader=block_source)
            self.no_diffusion_program = self.ctx.program(vertex_shader=vertex_source, fragment_shader=no_diffusion_source)
            # Crear los VAOs
            vertices = np.array([-1, -1, 1, -1, 1, 1, -1, 1], dtype='f4')
            indices = np.array([0, 1, 2, 0, 2, 3], dtype='i4')

            vbo = self.ctx.buffer(vertices)
            ebo = self.ctx.buffer(indices)

            self.display_vao = self.ctx.vertex_array(self.display_program, [(vbo, '2f', 'aPos')], index_buffer=ebo)
            self.activate_cell_vao = self.ctx.vertex_array(self.activate_cell_program, [(vbo, '2f', 'aPos')], index_buffer=ebo)
            self.fhn_vao = self.ctx.vertex_array(self.fhn_program, [(vbo, '2f', 'aPos')], index_buffer=ebo)
            self.block_vao = self.ctx.vertex_array(self.block_program, [(vbo, '2f', 'aPos')], index_buffer=ebo)
            self.no_diffusion_vao = self.ctx.vertex_array(self.no_diffusion_program, [(vbo, '2f', 'aPos')], index_buffer=ebo)
            # Crear las texturas y FBOs
            for _ in range(2):
                tex = self.ctx.texture((self.config.grid_width, self.config.grid_height), 4, dtype='f4')
                tex.filter = (moderngl.NEAREST, moderngl.NEAREST)
                self.textures.append(tex)
                self.fbos.append(self.ctx.framebuffer(color_attachments=[tex]))
            # Crear textura separada para máscara de no-difusión (1 canal, todo 1.0 = difusión normal)
            self.no_diffusion_data = np.ones((self.config.grid_height, self.config.grid_width), dtype='f4')
            self.no_diffusion_mask = self.ctx.texture(
                (self.config.grid_width, self.config.grid_height), 1, dtype='f4',
                data=self.no_diffusion_data.tobytes()
            )
            self.no_diffusion_mask.filter = (moderngl.NEAREST, moderngl.NEAREST)
            # Máscara de ROIs de voltaje para overlay visual
            self._build_voltage_roi_mask(DEFAULT_VOLTAGE_ROIS, DEFAULT_VOLTAGE_ZONE_SIZE)
            self.voltage_roi_mask = self.ctx.texture(
                (self.config.grid_width, self.config.grid_height), 1, dtype='f4',
                data=self.voltage_roi_mask_data.tobytes()
            )
            self.voltage_roi_mask.filter = (moderngl.NEAREST, moderngl.NEAREST)
            # Pre-generar pool de texturas de ruido (distribución normal)
            for _ in range(self.noise_pool_size):
                noise = np.random.randn(self.config.grid_height, self.config.grid_width, 4).astype('f4') * self.config.noise_amplitude
                tex = self.ctx.texture((self.config.grid_width, self.config.grid_height), 4, dtype='f4')
                tex.filter = (moderngl.NEAREST, moderngl.NEAREST)
                tex.repeat_x = True
                tex.repeat_y = True
                tex.write(noise.tobytes())
                self.noise_pool.append(tex)
            QtCore.QTimer.singleShot(0, self.perform_initial_render)
        except Exception as e:
            print(f"Error durante la inicialización de OpenGL: {e}")
            self.window().close()

    def perform_initial_render(self):
        if self.config.initial_pattern == "square":
            self.run_init_square_shader()
        elif self.config.initial_pattern == "two_spots":
            self.run_init_two_spots_shader()
        elif self.config.initial_pattern == "brain":
            self.run_brain_init_shader()
        self._is_initialized = True
        self._reset_tracking()
        self.update()

    def regenerate_noise_pool(self):
        """
        Regenera las texturas de ruido con la amplitud actual de config.noise_amplitude.
        Esto se llama cada vez que se cambia sigma en el barrido, para que no se usen
        las mismas texturas siempre
        """
        self.makeCurrent()
        try:
            for tex in self.noise_pool:
                noise = np.random.randn(self.config.grid_height, self.config.grid_width, 4).astype('f4') * self.config.noise_amplitude
                tex.write(noise.tobytes())
        finally:
            self.doneCurrent()

    def _reset_tracking(self):
        """
        Reinicia todas las mascaras y flags de deteccion.
        """
        self.prev_excited[:] = False
        self.ever_activated[:] = False
        self.reached[:] = False
        self.auto_excited = False
        self.hit_target = False
        self.system_dead = False
        self.stagnated = False
        self._last_u_max = 1.0
        self._prev_reached_count = 0
        self._stagnation_count = 0

        # Semilla causal: el patron inicial (cuadrado en el centro)
        cx = self.config.grid_width // 2
        cy = self.config.grid_height // 2
        s = self.config.spot_size // 2
        self.reached[cy - s:cy + s, cx - s:cx + s] = True
        self.ever_activated[cy - s:cy + s, cx - s:cx + s] = True

    def paintGL(self):
        if not self._is_initialized: 
            return
        
        paint_fbo = self.ctx.detect_framebuffer()
        paint_fbo.use()

        self.ctx.clear(0.1, 0.1, 0.1)

        self.display_program['u_zoom_level'].value = self.zoom_level
        self.display_program['u_view_offset'].value = (self.view_offset_x, self.view_offset_y)
        self.display_program['u_grid_size'].value = (self.config.grid_width, self.config.grid_height)

        # Brain overlay uniforms
        use_brain = self.use_brain_texture and self.brain_texture is not None
        self.display_program['u_use_brain'].value = use_brain
        self.display_program['u_show_brain_regions'].value = self.show_brain_regions
        self.display_program['u_show_brain_boundary'].value = self.show_brain_boundary
        self.display_program['u_show_voltage_rois'].value = self.show_voltage_rois
        if use_brain:
            self.display_program['u_black_threshold'].value = self.config.brain_black_threshold
            self.display_program['u_white_threshold'].value = self.config.brain_white_threshold
            self.brain_texture.use(location=1)
            self.display_program['u_brain_texture'].value = 1

        self.textures[self.current_texture_idx].use(location=0)
        self.display_program['u_state_texture'].value = 0

        # Mascara de no-difusion
        self.no_diffusion_mask.use(location=2)
        self.display_program['u_no_diffusion_mask'].value = 2

        # Mascara de zonas de voltaje
        if self.voltage_roi_mask is not None:
            self.voltage_roi_mask.use(location=3)
            self.display_program['u_voltage_roi_mask'].value = 3

        self.display_vao.render(moderngl.TRIANGLES)

    def _build_voltage_roi_mask(self, rois, zone_size):
        """
        Construye una máscara binaria con cuadrados centrados en cada ROI.
        """
        h, w = self.config.grid_height, self.config.grid_width
        mask = np.zeros((h, w), dtype='f4')
        for x, y, _ in rois:
            x0 = max(0, x - zone_size)
            x1 = min(w, x + zone_size + 1)
            y0 = max(0, y - zone_size)
            y1 = min(h, y + zone_size + 1)
            mask[y0:y1, x0:x1] = 1.0
        self.voltage_roi_mask_data = mask

    def _release_resources(self):

        #print("Liberando recursos de ModernGL...")
        self.makeCurrent()
        try:
            for fbo in self.fbos: 
                fbo.release()
            for texture in self.textures: 
                texture.release()
            if self.display_vao: 
                self.display_vao.release()
            if self.activate_cell_vao: 
                self.activate_cell_vao.release()
            if self.display_program: 
                self.display_program.release()
            if self.activate_cell_program: 
                self.activate_cell_program.release()
            if self.fhn_vao: 
                self.fhn_vao.release()
            if self.fhn_program: 
                self.fhn_program.release()
            if self.block_program: 
                self.block_program.release()
            if self.block_vao: 
                self.block_vao.release()
            if self.no_diffusion_program:
                self.no_diffusion_program.release()
            if self.no_diffusion_vao:
                self.no_diffusion_vao.release()
            if self.no_diffusion_mask:
                self.no_diffusion_mask.release()
            if self.voltage_roi_mask:
                self.voltage_roi_mask.release()
            if self.ctx: 
                self.ctx.release()
            for noise_tex in self.noise_pool:
                noise_tex.release()
            #print("Recursos liberados.")
        finally:
            self.doneCurrent()

    def next_generation(self):
        now = time.perf_counter()
        frame_dt = now - self.last_time
        self.last_time = now
        # No se hasta que punto es necesario limitar el dt, asi que lo dejo comentado por ahora
        # frame_dt = min(frame_dt, 0.1)  
        self.time_accumulator += frame_dt * self.config.time_scale
        max_steps = 300  # Evitar bucles infinitos en caso de que la simulación no pueda seguir el ritmo
        steps = 0
        while self.time_accumulator >= self.config.dt_simulation and steps < max_steps:
            self.run_fhn_shader()
            self.time_accumulator -= self.config.dt_simulation
            steps += 1
        self.update()
        
    def restart_grid(self):
        if self.config.initial_pattern == "square":
            self.run_init_square_shader()
        elif self.config.initial_pattern == "two_spots":
            self.run_init_two_spots_shader()
        elif self.config.initial_pattern == "brain":
            self.run_brain_init_shader()
        # Reiniciar mascara de no-difusion
        self.no_diffusion_data[:] = 1.0
        self.makeCurrent()
        try:
            self.no_diffusion_mask.write(self.no_diffusion_data.tobytes())
        finally:
            self.doneCurrent()
        self.update()

    def activate_cell(self, x, y):
        """
        Establece el estado de una celda en (x, y) al estado
        "more stable phase" para iniciar una nueva onda.
        """
        self.makeCurrent()
        try:
            source_idx = self.current_texture_idx
            dest_idx = 1 - source_idx

            self.fbos[dest_idx].use()

            self.activate_cell_program['u_grid_size'].value = (self.config.grid_width, self.config.grid_height)
            self.activate_cell_program['u_flip_coord'].value = (x, y)
            self.activate_cell_program['u_radius'].value = self.config.spot_size / 2.0

            self.textures[source_idx].use(location=0)
            self.activate_cell_program['u_state_texture'].value = 0

            self.activate_cell_vao.render(moderngl.TRIANGLES)
            self.current_texture_idx = dest_idx
        finally:
            self.doneCurrent()
        self.update()

    def run_init_square_shader(self):
        """
        Funcion para ejecutar el shader de inicializacion.
        """
        self.makeCurrent()
        try:
            # Todo negro excepto un cuadrado en el centro
            u_background = 0.0
            v_background = 0.0

            # Cuadrado del centro (valores sacados de "Pattern Formation of the FitzHugh-Nagumo Model:
            # Cellular Automata Approach")
            u_spot = 0.9
            v_spot = 0.11
            
            spot_size = self.config.spot_size # Tamaño del cuadrado
            # Inicializar con todo 0
            rgba_grid = np.zeros((self.config.grid_height, self.config.grid_width, 4), dtype='f4')
            rgba_grid[..., 0] = u_background
            rgba_grid[..., 1] = v_background
            rgba_grid[..., 3] = 1.0  # Canal Alpha

            # Calcular la posicion del centro
            center_x = self.config.grid_width // 2
            center_y = self.config.grid_height // 2
            
            start_x = center_x - spot_size // 2
            end_x = center_x + spot_size // 2
            start_y = center_y - spot_size // 2
            end_y = center_y + spot_size // 2

            # Se pinta el cuadrado con los valores spot
            # Igual habria que cambiar la condicion inicial
            rgba_grid[start_y:end_y, start_x:end_x, 0] = u_spot  # Canal R = u
            rgba_grid[start_y:end_y, start_x:end_x, 1] = v_spot  # Canal G = v

            # Se escribe la textura en la gpu
            dest_idx = 1 - self.current_texture_idx
            self.textures[dest_idx].write(rgba_grid.tobytes(), alignment=1)
            self.current_texture_idx = dest_idx
        finally:
            self.doneCurrent()

    def run_init_two_spots_shader(self):
        """
        Inicializa un estado con dos circulos excitados a ambos lados del centro, para probar la propagacion y colision de ondas.
        """
        self.makeCurrent()
        try:
            # Fondo apagado
            u_background = 0.0
            v_background = 0.0
            # Valores de los puntos excitados
            u_spot = 0.9
            v_spot = 0.11

            circle_radius = self.config.spot_size // 2

            rgba_grid = np.zeros((self.config.grid_height, self.config.grid_width, 4), dtype='f4')
            rgba_grid[..., 0] = u_background
            rgba_grid[..., 1] = v_background
            rgba_grid[..., 3] = 1.0  # Canal Alpha

            center_x_1 = self.config.grid_width // 4
            center_x_2 = 3 * self.config.grid_width // 4
            center_y = self.config.grid_height // 2

            for y in range(self.config.grid_height):
                for x in range(self.config.grid_width):
                    if (x - center_x_1) ** 2 + (y - center_y) ** 2 <= circle_radius ** 2:
                        rgba_grid[y, x, 0] = u_spot
                        rgba_grid[y, x, 1] = v_spot
                    elif (x - center_x_2) ** 2 + (y - center_y) ** 2 <= circle_radius ** 2:
                        rgba_grid[y, x, 0] = u_spot
                        rgba_grid[y, x, 1] = v_spot
            dest_idx = 1 - self.current_texture_idx
            self.textures[dest_idx].write(rgba_grid.tobytes(), alignment=1)
            self.current_texture_idx = dest_idx
        finally:
            self.doneCurrent()

    def run_brain_init_shader(self, image_path=None):
        """
        Carga la imagen de un cerebro y la usa como textura de regiones.
        También bloquea las celdas negras (canal azul = 1.0) en el estado inicial.
        """
        if image_path is None:
            image_path = Path(__file__).parent / "Cerebro.jpg"
        
        img = Image.open(image_path).convert('L')
        img = img.resize((self.config.grid_width, self.config.grid_height))
        img = img.transpose(Image.FLIP_TOP_BOTTOM)  # Flip vertical para coordenadas OpenGL
        
        brain_data = (np.array(img) / 255.0).astype('f4')  # Normalizar a [0, 1]

        # Crear (o recrear) la textura del cerebro
        if hasattr(self, 'brain_texture') and self.brain_texture is not None:
            self.brain_texture.release()
        self.brain_texture = self.ctx.texture(
            (self.config.grid_width, self.config.grid_height), 1,
            data=brain_data.tobytes(), dtype='f4'
        )
        self.brain_texture.filter = (moderngl.NEAREST, moderngl.NEAREST)
        self.use_brain_texture = True

        # Bloquear las celdas negras en el estado del grid
        self.makeCurrent()
        try:
            rgba_grid = np.zeros((self.config.grid_height, self.config.grid_width, 4), dtype='f4')
            rgba_grid[..., 3] = 1.0  # Alpha
            # Las celdas con intensidad por debajo del umbral negro se bloquean (canal azul = 1.0)
            black_mask = brain_data < self.config.brain_black_threshold
            rgba_grid[black_mask, 2] = 1.0  # Canal B = bloqueado

            dest_idx = 1 - self.current_texture_idx
            self.textures[dest_idx].write(rgba_grid.tobytes(), alignment=1)
            self.current_texture_idx = dest_idx
        finally:
            self.doneCurrent()

    def run_fhn_shader(self):
        """
        Ejecuta un solo paso del shader FHN. Para multiples pasos usar run_fhn_steps.
        """
        self.run_fhn_steps(1)

    def run_fhn_steps(self, n):
        """
        Ejecuta n pasos del shader FHN en un solo contexto GL.
        Mucho mas rapido que llamar a run_fhn_shader() n veces.
        """
        self.makeCurrent()
        try:
            # Configurar uniforms constantes una sola vez
            self.fhn_program['u_grid_size'].value = (self.config.grid_width, self.config.grid_height)
            self.fhn_program['dt'].value = self.config.dt_simulation
            self.fhn_program['sqrt_dt'].value = np.sqrt(self.config.dt_simulation)
            self.fhn_program['a'].value = self.config.a
            self.fhn_program['b'].value = self.config.b
            self.fhn_program['e'].value = self.config.e
            self.fhn_program['Du'].value = self.config.Du
            self.fhn_program['Dv'].value = self.config.Dv

            # Parámetros cerebro
            use_brain = self.use_brain_texture and self.brain_texture is not None
            self.fhn_program['u_use_brain'].value = use_brain
            if use_brain:
                self.fhn_program['a_white'].value = self.config.a_white
                self.fhn_program['Du_white'].value = self.config.Du_white
                self.fhn_program['u_black_threshold'].value = self.config.brain_black_threshold
                self.fhn_program['u_white_threshold'].value = self.config.brain_white_threshold

            # Mascara de no-difusion (textura separada, location 3)
            self.no_diffusion_mask.use(location=3)
            self.fhn_program['u_no_diffusion_mask'].value = 3

            for _ in range(n):
                source_idx = self.current_texture_idx
                dest_idx = 1 - source_idx

                self.fbos[dest_idx].use()
                self.textures[source_idx].use(location=0)
                self.fhn_program['u_state_texture'].value = 0

                noise_tex = self.noise_pool[self.noise_pool_idx % self.noise_pool_size]
                self.noise_pool_idx += 1
                noise_tex.use(location=1)
                self.fhn_program['u_noise_texture'].value = 1
                self.fhn_program['u_noise_offset'].value = (np.random.random(), np.random.random())

                if use_brain:
                    self.brain_texture.use(location=2)
                    self.fhn_program['u_brain_texture'].value = 2

                self.fhn_vao.render(moderngl.TRIANGLES)
                self.current_texture_idx = dest_idx

        finally:
            self.doneCurrent()

    def block_cell(self, x, y):
        """
        Bloquea una celda (actua como un muro)
        """
        self.makeCurrent()
        try:
            source_idx = self.current_texture_idx
            dest_idx = 1 - source_idx

            self.fbos[dest_idx].use()

            self.block_program['u_grid_size'].value = (self.config.grid_width, self.config.grid_height)
            self.block_program['u_block_coord'].value = (x, y)
            self.block_program['u_block_radius'].value = self.config.spot_size / 2.0

            self.textures[source_idx].use(location=0)
            self.block_program['u_state_texture'].value = 0

            self.block_vao.render(moderngl.TRIANGLES)
            self.current_texture_idx = dest_idx
        finally:
            self.doneCurrent()
        self.update()
    
    def no_diffusion_cell(self, x, y):
        """
        Establece una zona de no difusion, para simular lesiones.
        Escribe directamente en la textura de mascara separada (no se ping-pongea).
        """
        radius = self.config.spot_size / 2.0
        Y, X = np.ogrid[:self.config.grid_height, :self.config.grid_width]
        dist = np.sqrt((X - x)**2 + (Y - y)**2)
        self.no_diffusion_data[dist <= radius] = 0.0

        self.makeCurrent()
        try:
            self.no_diffusion_mask.write(self.no_diffusion_data.tobytes())
        finally:
            self.doneCurrent()
        self.update()

    def _read_u(self):
        """
        Lee la textura actual y devuelve un array con los valores de u (canal R)
        """
        tex = self.textures[self.current_texture_idx]
        raw = tex.read(alignment=1)
        arr = np.frombuffer(raw, dtype='f4').reshape((self.config.grid_height, self.config.grid_width, 4))
        return arr[..., 0] # Canal R = u
    
    def _update_ever_activated(self, u_values):
        """
        Marca en ever_activated las celulas que superan u_on durante
        2 checks de analisis consecutivos. Esto filtra picos de ruido
        transitorios que solo duran 1 check.
        """
        currently_excited = u_values >= self.u_on
        # Solo las que estaban excitadas tambien en el check anterior
        confirmed = currently_excited & self.prev_excited
        self.ever_activated |= confirmed
        # Guardar el estado actual para la proxima comparacion
        self.prev_excited = currently_excited.copy()

    def _update_causality(self, max_iters=20):
        """
        Flood fill: expande 'reached' a traves de ever_activated con puente
        Solo marca auto-excitacion si hay celdas lejos del frente causal (hay que
        sacrificar un poco de sensibilidad para evitar falsos positivos por ruido o 
        pequeñas burbujas que se desprenden del frente)
        """
        # Expandir reached puenteando huecos pequenos en ever_activated
        bridge = binary_dilation(self.ever_activated, structure=self._struct_bridge)
        for _ in range(max_iters):
            expanded = binary_dilation(self.reached, structure=self._struct_bridge)
            new = expanded & bridge & ~self.reached
            if not np.any(new):
                break
            self.reached |= new

        # Comprobar auto-excitacion
        non_causal = self.ever_activated & ~self.reached
        if not np.any(non_causal):
            return
        # Dilatar reached con el margen de seguridad grande (radio 15)
        # Celdas dentro de este margen se consideran parte de la onda (gaps, blobs...)
        safety_zone = binary_dilation(self.reached, structure=self._struct_safety)
        truly_isolated = non_causal & ~safety_zone
        if np.any(truly_isolated):
            self.auto_excited = True

    def _check_system_dead(self, u_values):
        """
        Detecta si todo el sistema ha vuelto al reposo (onda muerta).
        """
        self._last_u_max = float(u_values.max())
        # Solo declarar muerto si alguna vez hubo activacion (para no cortar al inicio)
        if np.any(self.ever_activated) and self._last_u_max < self.u_dead:
            self.system_dead = True

    def _check_stagnation(self, stagnation_limit=10):
        """
        Detecta si la region 'reached' ha dejado de crecer (onda estancada).
        No lo he visto ocurrir, pero por si acaso lo dejo como criterio de 
        fallo, porque el ruido puede hacer que la onda no "muera" pero en verdad son puntos
        aleatorios
        """
        current_count = int(np.sum(self.reached))
        if current_count <= self._prev_reached_count:
            self._stagnation_count += 1
        else:
            self._stagnation_count = 0
        self._prev_reached_count = current_count
        if self._stagnation_count >= stagnation_limit:
            self.stagnated = True

    def _check_target_hit(self):
        """
        Comprueba si la onda causal (reached) ha llegado a la columna derecha.
        Lo ideal sería marcar cualquiera de las paredes, pero en como se propaga como
        una onda circular, no importa mucho
        """
        if np.any(self.reached[:, -1]):
            self.hit_target = True

    def analyze_state(self):
        """
        Lee el estado de la GPU, actualiza mascaras y comprueba condiciones
        """
        self.makeCurrent()
        try:
            u = self._read_u()
        finally:
            self.doneCurrent()
        self._update_ever_activated(u)
        self._update_causality()
        self._check_target_hit()
        self._check_system_dead(u)
        self._check_stagnation()

    def run_single_trial(self, max_steps=10000, analyze_every=1, verbose=True, stop_on_auto_excitation=False):
        """
        Ejecuta un ensayo completo de propagacion de onda.
        Esta funcion solo se usa en un codigo, seguramente se podria eliminar
        Devuelve un dict con los resultados:
            success: bool  - la onda alcanzo el objetivo sin autoexcitacion
            hit_target: bool
            auto_excited: bool
            steps: int
            sim_time: float
        Si stop_on_auto_excitation=True, para en cuanto detecta autoexcitacion.
        """
        self.makeCurrent()
        try:
            self.run_init_square_shader()
        finally:
            self.doneCurrent()

        self._reset_tracking()

        t = 0.0
        steps = 0

        while steps < max_steps and not self.hit_target and not self.system_dead and not self.stagnated:
            if stop_on_auto_excitation and self.auto_excited:
                break
            batch = min(analyze_every, max_steps - steps)
            self.run_fhn_steps(batch)
            steps += batch
            t += batch * self.config.dt_simulation
            self.analyze_state()

            if verbose and steps % 2000 == 0:
                n_ever = int(np.sum(self.ever_activated))
                n_reached = int(np.sum(self.reached))
                print(f"  step {steps}/{max_steps}  t={t:.2f}s  "
                      f"ever_activated={n_ever}  reached={n_reached}  "
                      f"auto_excited={self.auto_excited}")

        success = self.hit_target and not self.auto_excited

        if verbose:
            if success:
                print(f"ÉXITO: La onda alcanzó la pared en {t:.2f}s ({steps} pasos) sin autoexcitación.")
            elif self.hit_target and self.auto_excited:
                print(f"FALLO (autoexcitación): La onda llegó en {t:.2f}s pero hubo activación espontánea.")
            elif self.system_dead:
                print(f"FALLO (sistema muerto): Toda la actividad cesó en {t:.2f}s ({steps} pasos).")
            elif self.stagnated:
                print(f"FALLO (estancado): La onda dejó de avanzar en {t:.2f}s ({steps} pasos).")
            else:
                print(f"FALLO (timeout): La onda no alcanzó la pared tras {t:.2f}s ({steps} pasos).")

        return {
            "success": success,
            "hit_target": self.hit_target,
            "auto_excited": self.auto_excited,
            "system_dead": self.system_dead,
            "stagnated": self.stagnated,
            "steps": steps,
            "sim_time": t,
        }

    def wheelEvent(self, event):
        """
        Evento de rueda del raton para zoom 
        """
        mouse_pos = event.position()
        grid_pos_before_zoom = self._pixel_to_grid(mouse_pos)
        zoom_factor = 1.05

        if event.angleDelta().y() > 0: 
            self.zoom_level *= zoom_factor
        else: 
            self.zoom_level /= zoom_factor

        self.zoom_level = max(0.2, min(self.zoom_level, 20.0))

        grid_pos_after_zoom = self._pixel_to_grid(mouse_pos)

        self.view_offset_x += grid_pos_before_zoom.x() - grid_pos_after_zoom.x()
        self.view_offset_y += grid_pos_before_zoom.y() - grid_pos_after_zoom.y()

        self.update()

    def mousePressEvent(self, event):
        """
        Evento de pulsar un boton del raton
        """
        if event.button() == QtCore.Qt.LeftButton:
            grid_pos = self._pixel_to_grid(event.position())
            grid_x = int(grid_pos.x())
            grid_y = int(grid_pos.y())

            if 0 <= grid_x < self.config.grid_width and 0 <= grid_y < self.config.grid_height:
                if event.modifiers() & QtCore.Qt.ShiftModifier:
                    self.no_diffusion_cell(grid_x, grid_y) 
                else:
                    self.activate_cell(grid_x, grid_y)
        elif event.button() == QtCore.Qt.RightButton:
            self.panning = True
            self.last_pan_pos = event.position()
            self.setCursor(QtCore.Qt.ClosedHandCursor)
        elif event.button() == QtCore.Qt.MiddleButton:
            grid_pos = self._pixel_to_grid(event.position())
            grid_x = int(grid_pos.x())
            grid_y = int(grid_pos.y())

            if 0 <= grid_x < self.config.grid_width and 0 <= grid_y < self.config.grid_height: 
                self.block_cell(grid_x, grid_y)
        event.accept()

    def mouseMoveEvent(self, event):
        """
        Evento de mover el raton para arrastre
        """
        grid_pos = self._pixel_to_grid(event.position())
        grid_x = int(grid_pos.x())
        grid_y = int(grid_pos.y())
        if 0 <= grid_x < self.config.grid_width and 0 <= grid_y < self.config.grid_height:
            self.cursor_pos_changed.emit(grid_x, grid_y)

        if self.panning:
            delta = event.position() - self.last_pan_pos
            self.last_pan_pos = event.position()

            grid_units_visible_x = self.config.grid_width / self.zoom_level
            grid_units_visible_y = self.config.grid_height / self.zoom_level

            delta_grid_x = (delta.x()) * grid_units_visible_x / self.width()
            delta_grid_y = (delta.y()) * grid_units_visible_y / self.height()

            self.view_offset_x -= delta_grid_x
            self.view_offset_y += delta_grid_y

            self.update()

    def mouseReleaseEvent(self, event):
        """
        Evento de soltar un boton del raton
        """
        if self.panning and (event.button() == QtCore.Qt.MiddleButton or event.button() == QtCore.Qt.RightButton):
            self.panning = False
            self.setCursor(QtCore.Qt.ArrowCursor)
        event.accept()

    def _pixel_to_grid(self, pos):
        """
        Funcion para convertir coordenadas de pixel a coordenadas de la cuadricula
        """
        dpr = self.devicePixelRatio()
        pixel_x = pos.x() * dpr
        pixel_y = pos.y() * dpr

        view_width = self.width() * dpr
        view_height = self.height() * dpr

        norm_x = pixel_x / view_width - 0.5
        norm_y = (view_height - pixel_y) / view_height - 0.5

        grid_units_visible_x = self.config.grid_width / self.zoom_level
        grid_units_visible_y = self.config.grid_height / self.zoom_level

        grid_x = self.view_offset_x + norm_x * grid_units_visible_x
        grid_y = self.view_offset_y + norm_y * grid_units_visible_y
        
        return QtCore.QPointF(grid_x, grid_y)

    # En grid_widget_modern.py

    def save_pattern(self, file_path: str):
        """
        Guarda la textura actual en un archivo de imagen
        """
        self.makeCurrent()
        try:
            # Leer la textura actual
            texture = self.textures[self.current_texture_idx]
            # Pasar la textura a un array
            raw_data = texture.read(alignment=1)
            width, height = texture.size
            components = texture.components
            #print("Guardando patrón")
            # Pasar a un array de floats
            float_array = np.frombuffer(raw_data, dtype=np.float32) # El dtype es f32 para 4 componentes (RGBA)
            float_array = float_array.reshape((height, width, components))
            # Pasar a un array de uint8
            uint8_array = (float_array * 255).astype(np.uint8)
            # Crear la imagen con PIL y guardarla
            image = Image.fromarray(uint8_array, 'RGBA' if components == 4 else 'RGB')
            # En openGL el eje y está invertido respecto a PIL
            image = image.transpose(Image.FLIP_TOP_BOTTOM)
            image.save(file_path)
            #print(f"Patrón guardado correctamente en: {file_path}")

        except Exception as e:
            print(f"Se ha producido un error: {e}")
            import traceback
            traceback.print_exc()
        finally:
            self.doneCurrent()
            

    def import_pattern(self, file_path: str):
        """
        Importa un patrón desde un archivo de imagen
        """
        self.makeCurrent()
        try:
            # Abrir la imagen
            image = Image.open(file_path)
            image = image.resize((self.config.grid_width, self.config.grid_height))
            image = image.convert("RGBA") 
            image = image.transpose(method=Image.Transpose.FLIP_TOP_BOTTOM) # ModernGL tiene el eje y cambiado
            # El array uint8 viene de la imagen
            uint8_array = np.array(image)
            # Convertir a float32
            float_array = (uint8_array / 255.0).astype(np.float32)
            # Pasar a bytes
            data_for_texture = float_array.tobytes()
            # Aplicar la imagen a la textura que no está en pantalla
            dest_idx = 1 - self.current_texture_idx
            self.textures[dest_idx].write(data_for_texture, alignment=1)

            self.current_texture_idx = dest_idx

            print(f"Patrón importado desde {file_path}")

        except Exception as e:
            print(f"Error al importar el patrón: {e}")

        finally:
            self.doneCurrent()

            self.update()